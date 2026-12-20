"""Inspect Bambu project slots and export editable U1 projects together or by plate."""

import copy
import io
import json
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import pairwise
from xml.parsers import expat

PROJECT = 'Metadata/project_settings.config'
MODELS = 'Metadata/model_settings.config'
SLICE = 'Metadata/slice_info.config'
MAIN = '3D/3dmodel.model'
RELS = '3D/_rels/3dmodel.model.rels'
HEIGHTS = 'Metadata/layer_heights_profile.txt'
LAYERS = 'Metadata/custom_gcode_per_layer.xml'
CORE = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
PROD = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'
ET.register_namespace('', CORE)
ET.register_namespace('p', PROD)
ET.register_namespace('BambuStudio', 'http://schemas.bambulab.com/package/2021')
MAX_TOOLS = 4
PAINT = re.compile(rb'(\b(?:paint_color|(?:[\w.-]+:)?mmu_segmentation)\s*=\s*")([0-9a-fA-F]+)(")')
PAINT_COUNT = re.compile(rb'\b(?:paint_color|(?:[\w.-]+:)?mmu_segmentation)\s*=')
NUM = re.compile(r'[1-9][0-9]{0,4}\Z')


class Unsupported(ValueError):
    pass


def settings(z, n=PROJECT):
    config = json.loads(z.read(n))
    if not isinstance(config, dict):
        raise Unsupported("Expected an object in the project settings.")
    return config


def xml(z, n):
    return ET.fromstring(z.read(n))


def tree(x):
    return ET.tostring(x, encoding='utf-8', xml_declaration=True)


def metas(el):
    return {m.get('key'): m.get('value') for m in el.findall('metadata')}


def meta_set(el, key, v):
    node = el.find(f'metadata[@key="{key}"]')
    if node is None:
        node = ET.SubElement(el, 'metadata', key=key)
    node.set('value', str(v))


def parse_paint(value, replace=None):
    """Read Bambu TriangleSelector nibbles right to left.

    The low two bits encode a split into 2–4 children. A leaf stores the slot
    in the high bits, with an extra nibble for slots 3 and up. Slot 0 inherits
    its part's material. Preserve all split nodes when renumbering leaves.
    """
    raw = [int(c, 16) for c in value.decode()[::-1]]
    out = []
    used = set()
    idx = 0

    def step(depth):
        nonlocal idx
        if depth > 20 or idx == len(raw):
            raise Unsupported("Unsupported or damaged painted triangle.")
        n = raw[idx]
        idx += 1
        split = n & 3
        if split:
            out.append(n)
            for _ in range(split + 1):
                step(depth + 1)
            return
        state = n >> 2
        if state == 3:
            if idx == len(raw):
                raise Unsupported("Missing painted filament ID.")
            state += raw[idx]
            idx += 1
        if state:
            used.add(state)
        if replace is not None and state:
            if state not in replace:
                raise Unsupported("Unmapped painted filament.")
            state = replace[state]
        out.extend([12, state - 3] if state >= 3 else [state << 2])

    step(0)
    if idx != len(raw):
        raise Unsupported("Unrecognized painted triangle encoding.")
    return used, ''.join(format(x, 'X') for x in out[::-1]).encode()


def paint_in(data, remap=None):
    used = set()
    if not PAINT_COUNT.search(data):
        return data, used
    count = sum(1 for _ in PAINT_COUNT.finditer(data))

    def sub(m):
        ids, value = parse_paint(m[2], remap)
        used.update(ids)
        return m[1] + value + m[3] if remap is not None else m[0]

    if remap is None:
        for match in PAINT.finditer(data):
            sub(match)
            count -= 1
    else:
        data, rewritten = PAINT.subn(sub, data)
        count -= rewritten
    if count:
        raise Unsupported("Unsupported painted triangle attribute.")
    return data, used


def archive_check(z):
    names = z.namelist()
    if any(
        x.flag_bits & 1 or x.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        for x in z.infolist()
    ):
        raise Unsupported("Expected an unencrypted 3MF with stored or deflated entries.")
    if len(names) > 1600 or sum(x.file_size for x in z.infolist()) > 650 * 1024 * 1024:
        raise Unsupported("The project is too large to safely convert.")
    if len(names) != len(set(names)) or any(
        n.startswith('/') or '\\' in n or '..' in n.split('/') for n in names
    ):
        raise Unsupported("The 3MF contains ambiguous archive paths.")


def palette(cfg):
    colors = cfg.get('filament_colour', [])
    kinds = cfg.get('filament_type', [])
    if (
        not isinstance(colors, list)
        or not isinstance(kinds, list)
        or not 1 <= len(colors) <= 16
        or len(kinds) != len(colors)
    ):
        raise Unsupported("Expected a complete 1–16 filament palette in the Bambu project.")
    if any(
        not isinstance(c, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?', c)
        for c in colors
    ):
        raise Unsupported("Unrecognized filament colour.")
    if any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9 _+./()-]{1,40}', k) for k in kinds):
        raise Unsupported("Unrecognized filament material.")
    return [{'id': str(i + 1), 'color': c[:7].upper(), 'type': kinds[i]} for i, c in enumerate(colors)]


def bounds(config):
    if not isinstance(config.get('printable_area'), list) or any(
        not isinstance(p, str) for p in config['printable_area']
    ):
        raise Unsupported("Missing print bed geometry.")
    pts = [tuple(map(float, p.split("x"))) for p in config['printable_area']]
    if len(pts) < 4 or any(len(p) != 2 or not all(math.isfinite(c) for c in p) for p in pts):
        raise Unsupported("Unsupported print bed geometry.")
    lo = [min(p[i] for p in pts) for i in range(2)]
    hi = [max(p[i] for p in pts) for i in range(2)]
    return lo, hi


def external_objects(data):
    """Index object byte ranges without building a tree of millions of triangles.

    Keep the original XML (including required namespace prefixes) when splitting.
    Expat reports the start of each closing tag, or the next byte for an empty tag.
    """
    if b'\0' in data or b'<!DOCTYPE' in data:
        raise Unsupported("Expected an external mesh in UTF-8 without a DTD.")
    parser = expat.ParserCreate(namespace_separator='}')
    objects = {}
    parents = []
    current = None
    start = 0

    def begin(name, attrs):
        nonlocal current, start
        tag = name.rsplit('}', 1)[-1]
        if tag == 'component':
            raise Unsupported("Nested external mesh links are not supported.")
        if tag == 'object':
            current = attrs.get('id')
            if parents != ['model', 'resources'] or not current or current in objects:
                raise Unsupported("Missing or ambiguous external mesh object ID.")
            start = parser.CurrentByteIndex
        parents.append(tag)

    def end(name):
        if parents.pop() == 'object':
            stop = parser.CurrentByteIndex
            if data.startswith(b'</', stop):
                close = data.index(b'>', stop)
                if data[stop + 2 : close].rstrip().split(b':')[-1] == b'object':
                    stop = close + 1
            objects[current] = (start, stop)

    parser.StartElementHandler = begin
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as error:
        raise Unsupported("Invalid external mesh XML.") from error
    finally:
        # Release the callbacks that reference the parser and the full mesh.
        parser.StartElementHandler = parser.EndElementHandler = None
    return objects


def without_objects(data, omitted):
    """Remove ranges in document order, leaving all other resources untouched."""
    if not omitted:
        return data
    chunks = []
    view = memoryview(data)
    cursor = 0
    for start, stop in omitted:
        chunks.append(view[cursor:start])
        cursor = stop
    chunks.append(view[cursor:])
    return b''.join(chunks)


@dataclass
class Project:
    models: ET.Element
    main: ET.Element
    config: dict
    count: int  # Includes empty plates for positioning in the original grid.
    plates: list
    filaments: list
    skipped_duplicates: list[str] = field(default_factory=list)
    height_profiles: dict = field(default_factory=dict)

    def plan(self):
        return [{k: p[k] for k in ('number', 'name', 'used', 'changes')} for p in self.plates]


def geometry_dependencies(ids, res, docpaths):
    """Walk internal components and resolve references to external objects by file."""
    references = defaultdict(set)
    dependencies = set()
    visiting = set()

    def collect(key):
        if key in visiting:
            raise Unsupported("Circular geometry reference.")
        if key in dependencies:
            return
        visiting.add(key)
        if key not in res:
            raise Unsupported("A plate references missing geometry.")
        dep = res[key]
        dependencies.add(key)
        for comp in dep.findall('.//{*}component'):
            path = comp.get('{' + PROD + '}path')
            if path:
                path = path.lstrip('/')
                if (
                    path == MAIN
                    or path not in docpaths
                    or not path.startswith("3D/")
                    or not path.endswith(".model")
                ):
                    raise Unsupported("A plate references an unsupported external mesh.")
                references[path].add(comp.get('objectid'))
            else:
                collect(comp.get('objectid'))
        visiting.remove(key)

    for k in ids:
        collect(k)
    return dependencies, references


def transform_values(node):
    try:
        values = [float(v) for v in node.get('transform', '1 0 0 0 1 0 0 0 1 0 0 0').split()]
    except ValueError:
        raise Unsupported("Invalid geometry transform.") from None
    if len(values) != 12 or not all(math.isfinite(v) for v in values):
        raise Unsupported("Invalid geometry transform.")
    return values


def duplicate_signature(item, obj, res):
    """Compare self-contained copies, ignoring only IDs, production UUIDs and XY placement."""
    key = item.get('objectid')
    resource = res.get(key)
    if key not in obj or resource is None or item.get('printable', '1') != '1':
        return None
    component = resource.find('{*}components/{*}component')
    if (
        component is None
        or not component.get(f'{{{PROD}}}path')
        or len(resource) != 1
        or len(resource[0]) != 1
    ):
        return None
    resource, model, placement = map(copy.deepcopy, (resource, obj[key], item))
    resource.attrib.pop('id')
    model.attrib.pop('id')
    placement.attrib.pop('objectid')
    transform = transform_values(placement)
    transform[9:11] = [0, 0]
    placement.set('transform', ' '.join(map(str, transform)))
    for node in (resource, resource[0][0], placement):
        node.attrib.pop(f'{{{PROD}}}UUID', None)
    return tuple(tree(node).strip() for node in (resource, model, placement))


def mesh_footprint(z, component, item):
    """Bound the referenced mesh in build coordinates, relative to the item's XY."""
    part = transform_values(component)
    placement = transform_values(item)
    placement[9:11] = [0, 0]
    low, high = [math.inf] * 2, [-math.inf] * 2
    selected = False

    def transform(point, matrix):
        return [matrix[9 + i] + sum(point[j] * matrix[3 * j + i] for j in range(3)) for i in range(3)]

    def start(name, attrs):
        nonlocal selected
        tag = name.rsplit('}', 1)[-1]
        if tag == 'model' and attrs.get('unit', 'millimeter') != 'millimeter':
            raise Unsupported("Only millimeter projects are supported.")
        if tag == 'object':
            selected = attrs.get('id') == component.get('objectid')
        elif selected and tag == 'vertex':
            try:
                point = [float(attrs.get(k, 'nan')) for k in 'xyz']
            except ValueError:
                raise Unsupported("Invalid external mesh vertex.") from None
            world = transform(transform(point, part), placement)
            for i in range(2):
                if not math.isfinite(world[i]):
                    raise Unsupported("Invalid external mesh vertex.")
                low[i] = min(low[i], world[i])
                high[i] = max(high[i], world[i])

    def end(name):
        nonlocal selected
        if name.rsplit('}', 1)[-1] == 'object':
            selected = False

    # Stream the shared model already checked by external_objects. The build
    # item's origin alone cannot prove that the complete object is off the bed.
    parser = expat.ParserCreate(namespace_separator='}')
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    with z.open(component.get(f'{{{PROD}}}path').lstrip('/')) as stream:
        parser.ParseFile(stream)
    if not math.isfinite(low[0]):
        raise Unsupported("Missing external mesh vertices.")
    return low, high


def omit_off_plate_duplicates(z, project, obj, res, instances, assigned):
    """Omit only independent copies whose entire footprint is off every source plate."""
    missing = [
        key for key, items in instances.items() for i in range(len(items)) if (key, i) not in assigned
    ]
    if not missing:
        return
    error = "Some build objects aren't assigned to a supported plate."
    linked = {
        c.get('objectid')
        for c in project.main.findall('.//{*}component')
        if not c.get(f'{{{PROD}}}path')
    }
    if any(
        key in linked or len(instances[key]) != 1 or not NUM.fullmatch(key or '') for key in missing
    ):
        raise Unsupported(error)

    lo, hi = bounds(project.config)
    width, height = [hi[i] - lo[i] for i in range(2)]
    if width <= 0 or height <= 0:
        raise Unsupported("Unsupported print bed geometry.")
    cols = math.isqrt(project.count - 1) + 1
    beds = [
        (lo[0] + i % cols * width * 1.2, lo[1] - i // cols * height * 1.2) for i in range(project.count)
    ]
    originals = defaultdict(list)
    for plate in project.plates:
        for key, item in plate['pairs']:
            if key in project.height_profiles:
                # A curve on either copy makes the print settings different.
                continue
            signature = duplicate_signature(item, obj, res)
            if signature:
                originals[signature].append((item, beds[plate['number'] - 1]))

    footprints = {}
    for key in missing:
        item = instances[key][0]
        signature = duplicate_signature(item, obj, res)
        if key in project.height_profiles or signature not in originals:
            raise Unsupported(error)
        if signature not in footprints:
            low, high = mesh_footprint(z, res[key][0][0], item)
            for source, (x, y) in originals[signature]:
                sx, sy = transform_values(source)[9:11]
                if (
                    x <= sx + low[0] <= sx + high[0] <= x + width
                    and y <= sy + low[1] <= sy + high[1] <= y + height
                ):
                    break
            else:
                raise Unsupported(error)
            footprints[signature] = low, high
        low, high = footprints[signature]
        dx, dy = transform_values(item)[9:11]
        if any(
            dx + low[0] <= x + width
            and dx + high[0] >= x
            and dy + low[1] <= y + height
            and dy + high[1] >= y
            for x, y in beds
        ):
            raise Unsupported(error)

    # Only the parsed copies change, and only after every omission is proven safe.
    for key in missing:
        project.main.find('{*}build').remove(instances[key][0])
        project.main.find('{*}resources').remove(res[key])
        project.models.remove(obj[key])
    for group in project.models.findall('assemble'):
        for entry in group.findall('assemble_item'):
            if entry.get('object_id') in missing:
                group.remove(entry)
    project.skipped_duplicates.extend(missing)


def _height(value):
    """Accept a positive decimal distance in mm, never slicer expressions."""
    if not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,20})?', str(value)) or float(value) <= 0:
        raise Unsupported("Invalid tool change or layer height.")
    return float(value)


def read_tool_changes(z):
    """Read only Bambu's declarative height/slot pairs, never arbitrary G-code."""
    if LAYERS not in z.namelist():
        return {}
    if z.getinfo(LAYERS).file_size > 1024 * 1024:
        raise Unsupported("Too many layer commands.")
    data = z.read(LAYERS)
    error = "Only height-based tool changes are supported. Remove other custom layer commands."
    if b'\0' in data or b'<!DOCTYPE' in data:
        raise Unsupported(error)
    root = ET.fromstring(data)
    if (
        root.tag != 'custom_gcodes_per_layer'
        or root.attrib
        or any((node.text or '').strip() or (node.tail or '').strip() for node in root.iter())
    ):
        raise Unsupported(error)
    changes = {}
    seen = set()
    for plate in root:
        if (
            plate.tag != 'plate'
            or plate.attrib
            or len(plate) < 2
            or plate[0].tag != 'plate_info'
            or set(plate[0].attrib) != {'id'}
            or not NUM.fullmatch(plate[0].get('id'))
            or plate[-1].tag != 'mode'
            or plate[-1].attrib != {'value': 'MultiAsSingle'}
            or any(len(child) for child in plate)
        ):
            raise Unsupported(error)
        number = int(plate[0].get('id'))
        if number in seen:
            raise Unsupported("Repeated plate in layer commands.")
        seen.add(number)
        events = []
        for layer in plate[1:-1]:
            if (
                layer.tag != 'layer'
                or set(layer.attrib) != {'type', 'extruder', 'top_z', 'gcode', 'color', 'extra'}
                or layer.get('type') != '2'
                or layer.get('gcode') != 'tool_change'
                or layer.get('extra') != ''
                or not NUM.fullmatch(layer.get('extruder'))
                or not re.fullmatch(r'#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?', layer.get('color'))
            ):
                raise Unsupported(error)
            height = _height(layer.get('top_z'))
            if events and height <= events[-1][0]:
                raise Unsupported("Tool changes must have increasing heights.")
            events.append((height, int(layer.get('extruder'))))
        # Bambu may retain an empty mode entry even for a deleted plate.
        if events:
            changes[number] = events
    return changes


def set_layer_grid(src, config):
    minimum = max(map(float, config['min_layer_height']))
    maximum = min(map(float, config['max_layer_height']))
    for key in ('initial_layer_print_height', 'layer_height'):
        value = _height(src.get(key))
        if not minimum <= value <= maximum:
            raise Unsupported("Source layer heights are outside the U1 profile's range.")
        config[key] = str(value)


def read_height_profiles(z, instances):
    """Legacy indices count distinct objects in build order, before any omissions."""
    if HEIGHTS not in z.namelist():
        return {}
    error = "Unsupported variable layer height profile."
    if z.getinfo(HEIGHTS).file_size > 4 * 1024 * 1024:
        raise Unsupported(error)
    lines = z.read(HEIGHTS).decode('ascii').splitlines()
    if lines and lines[0] == 'layer_heights_profile_format_version=1':
        lines.pop(0)
    by_id = lines and lines[0] == 'layer_heights_profile_format_version=2'
    order = list(instances)
    profiles = {}
    for raw in lines[1:] if by_id else lines:
        if not raw.strip():
            continue
        key, sep, values = raw.partition('|')
        ref = key.removeprefix('object_id=')
        if not sep or key == ref or not NUM.fullmatch(ref):
            raise Unsupported(error)
        if not by_id:
            if int(ref) > len(order):
                raise Unsupported(error)
            ref = order[int(ref) - 1]
        if ref not in instances or ref in profiles or not NUM.fullmatch(ref):
            raise Unsupported(error)
        fields = values.rstrip(';').split(';')
        if (
            len(fields) < 4
            or len(fields) % 2
            or any(not re.fullmatch(r'[0-9]{1,3}(?:[.][0-9]{1,20})?', v) for v in fields)
        ):
            raise Unsupported(error)
        levels = list(map(float, fields[::2]))
        if levels[0] != 0 or any(b < a for a, b in pairwise(levels)):
            raise Unsupported(error)
        profiles[ref] = fields
    return profiles


def apply_layer_settings(project, ps, config, files):
    """Use explicit object IDs so split files keep the right variable-height curves."""
    src = project.config
    if any(p['changes'] for p in project.plates) or project.height_profiles:
        set_layer_grid(src, config)
        # Keep only compatible process values. Never import printer or machine code.
        if src.get('support_type') == 'tree(manual)' and config.get('enable_support') == '1':
            config['support_type'] = 'tree(manual)'
        if re.fullmatch(r'(?:[0-9]{1,2}|100)%', str(src.get('sparse_infill_density'))):
            config['sparse_infill_density'] = src['sparse_infill_density']
        if re.fullmatch(r'[1-9]', str(src.get('wall_loops'))):
            config['wall_loops'] = str(src['wall_loops'])
    if not project.height_profiles:
        return
    active = set().union(*(p['objects'] for p in ps))
    lines = ['layer_heights_profile_format_version=2']
    minimum = max(map(float, config['min_layer_height']))
    maximum = min(map(float, config['max_layer_height']))
    for key, fields in project.height_profiles.items():
        if key not in active:
            continue
        if float(fields[-2]) > float(config['printable_height']) or any(
            not minimum <= float(h) <= maximum for h in fields[1::2]
        ):
            raise Unsupported("Variable layer heights are outside the U1 profile's range.")
        if any(p['changes'] and key in p['objects'] for p in ps):
            raise Unsupported(
                "Variable heights and scheduled tool changes on the same plate are unsupported."
            )
        lines.append(f"object_id={key}|" + ';'.join(fields))
    if len(lines) > 1:
        files[HEIGHTS] = ('\n'.join(lines) + '\n').encode('ascii')


def _tool_change_file(ps, config, remap=None):
    """Rebuild from validated numbers and the edited palette, on the original layer grid."""
    if not any(p['changes'] for p in ps):
        return {}
    first, step = float(config['initial_layer_print_height']), float(config['layer_height'])
    root = ET.Element('custom_gcodes_per_layer')
    for p in ps:
        if not p['changes']:
            continue
        node = ET.SubElement(root, 'plate')
        ET.SubElement(node, 'plate_info', id=str(1 if remap is not None else p['number']))
        last_layer = -1
        for height, old in p['changes']:
            index = round((height - first) / step)
            # Source heights are serialized from single-precision slicer coordinates.
            if (
                height > float(config['printable_height'])
                or index <= last_layer
                or abs(first + index * step - height) > 0.0001
            ):
                raise Unsupported("Tool change heights must fall on distinct printable layers.")
            last_layer = index
            slot = remap[old] if remap is not None else old
            ET.SubElement(
                node,
                'layer',
                top_z=str(height),
                type='2',
                extruder=str(slot),
                color=config['filament_colour'][slot - 1][:7],
                extra='',
                gcode='tool_change',
            )
        ET.SubElement(node, 'mode', value='MultiAsSingle')
    return {LAYERS: tree(root)}


def read_project(z):
    """Resolve build instances and compute the logical slots used on each plate."""
    archive_check(z)
    cfg = settings(z)
    filaments = palette(cfg)
    zroot = xml(z, MODELS)
    main = xml(z, MAIN)
    # Object and part metadata are reused. Reject executable overrides there too.
    for entry in zroot.iter('metadata'):
        key = entry.get('key', '').lower()
        if key in ('post_process', 'gcode') or key.endswith('_gcode'):
            raise Unsupported("Remove custom G-code and post-processing overrides before converting.")
    ps = zroot.findall('plate')
    obj = {o.get('id'): o for o in zroot.findall('object')}
    resources = main.find('{*}resources')
    build = main.find('{*}build')
    if resources is None or build is None or not 1 <= len(ps) <= 40:
        raise Unsupported("Missing or unsupported Bambu plate layout.")
    if main.get('unit', 'millimeter') != 'millimeter':
        raise Unsupported("Only millimeter projects are supported.")
    res = {o.get('id'): o for o in resources.findall('{*}object')}
    if (
        None in obj
        or None in res
        or len(obj) != len(zroot.findall('object'))
        or len(res) != len(resources.findall('{*}object'))
    ):
        raise Unsupported("Missing or ambiguous object IDs.")
    instances = defaultdict(list)
    for i in build.findall('{*}item'):
        instances[i.get('objectid')].append(i)
    docpaths = set(z.namelist())
    changes = read_tool_changes(z)
    external = {}
    result = []
    total = set()
    for idx, p in enumerate(ps, 1):
        label = metas(p)
        if label.get('plater_id') != str(idx):
            raise Unsupported("The Bambu plate numbers are missing or out of order.")
        pairs = []
        for m in p.findall("model_instance"):
            d = metas(m)
            key = d['object_id']
            ii = int(d['instance_id'])
            if not 0 <= ii < len(instances[key]) or (key, ii) in total:
                raise Unsupported("Ambiguous build instance membership.")
            total.add((key, ii))
            pairs.append((key, instances[key][ii]))
        if not pairs:
            continue
        ids = {key for key, _ in pairs}
        dependencies, references = geometry_dependencies(ids, res, docpaths)
        events = changes.pop(idx, [])
        used = {slot for _, slot in events}
        for k in ids:
            o = obj[k]
            if events and any(
                m.get('key') in ('layer_height', 'initial_layer_print_height')
                for m in o.iter('metadata')
            ):
                raise Unsupported("Tool changes with object-specific layer heights are unsupported.")
            value = metas(o).get('extruder', '1')
            if value == '0':
                value = '1'
            if not NUM.fullmatch(value):
                raise Unsupported("Invalid object filament ID.")
            used.add(int(value))
            for part in o.findall('part'):
                value = metas(part).get('extruder', '0')
                if value != '0':
                    if not NUM.fullmatch(value):
                        raise Unsupported("Invalid part filament ID.")
                    used.add(int(value))
        support = cfg.get('enable_support') in ('1', True) or any(
            m.get('key') == 'enable_support' and m.get('value') == '1'
            for k in ids
            for m in obj[k].findall('.//metadata')
        )
        if support:
            for key in ('support_filament', 'support_interface_filament'):
                for val in [cfg.get(key, '0')] + [
                    m.get('value') for k in ids for m in obj[k].findall(f'.//metadata[@key="{key}"]')
                ]:
                    if str(val) != '0':
                        if not NUM.fullmatch(str(val)):
                            raise Unsupported("Invalid support filament ID.")
                        used.add(int(val))
        for k in dependencies:
            used.update(paint_in(tree(res[k]))[1])
        # Each referenced part maps to the object ranges to omit on this plate.
        mesh_omissions = {}
        for path, selected in references.items():
            if path not in external:
                data = z.read(path)
                spans = external_objects(data)
                external[path] = (
                    spans,
                    {key: paint_in(data[start:stop])[1] for key, (start, stop) in spans.items()},
                )
            spans, painted = external[path]
            if not selected <= spans.keys():
                raise Unsupported("A component references a missing external mesh object.")
            for key in selected:
                used.update(painted[key])
            mesh_omissions[path] = [span for key, span in spans.items() if key not in selected]
        slug = re.sub(r'[^0-9A-Za-z]+', '-', label.get('plater_name') or f'plate-{idx}').strip('-')[:45]
        result.append(
            {
                'number': idx,
                'name': label.get('plater_name') or f'Plate {idx}',
                'node': p,
                'pairs': pairs,
                'objects': ids,
                'dependencies': dependencies,
                'mesh_omissions': mesh_omissions,
                'used': sorted(used),
                'changes': events,
                'support': support,
                'slug': slug,
            }
        )
    if changes:
        raise Unsupported("A tool change refers to a missing or empty plate.")
    if not result:
        raise Unsupported("Some build objects aren't assigned to a supported plate.")
    if any(x > len(filaments) for p in result for x in p['used']):
        raise Unsupported("A plate references a missing project filament.")
    project = Project(zroot, main, cfg, len(ps), result, filaments)
    project.height_profiles = read_height_profiles(z, instances)
    omit_off_plate_duplicates(z, project, obj, res, instances, total)
    return project


def inspect(z):
    project = read_project(z)
    return project.filaments, project.plan()


def check_export(z, ps):
    for path in z.namelist():
        if path == LAYERS:  # Parsed by read_tool_changes; the source XML is never copied.
            continue
        name = path.lower()
        if name.startswith('metadata/') and ('custom_gcode' in name or 'layer_config_ranges' in name):
            raise Unsupported(
                "Remove custom layer commands and layer-range overrides before converting."
            )
    blocked = [p for p in ps if len(p['used']) > MAX_TOOLS]
    if blocked:
        raise Unsupported(
            "More than four filaments on "
            + ", ".join(f"plate {p['number']} ({p['name']})" for p in blocked)
            + ". Edit those plates in your slicer. No colors were dropped."
        )


def keep_resource(name):
    return name in ('[Content_Types].xml', '_rels/.rels') or (
        name.startswith('Auxiliaries/') and name.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))
    )


def translate(item, dx, dy):
    fields = item.get('transform', '1 0 0 0 1 0 0 0 1 0 0 0').split()
    nums = transform_values(item)
    fields[9] = format(nums[9] + dx, '.12g')
    fields[10] = format(nums[10] + dy, '.12g')
    item.set('transform', ' '.join(fields))


def convert(
    z,
    output,
    configs,
    support_configs,
    slice_header,
    colors,
    profiles,
    profile_settings=None,
    *,
    project=None,
):
    """Write one compact project per nonempty plate, bundled if needed."""
    project = project or read_project(z)
    original, main, cfg = project.models, project.main, project.config
    count, ps = project.count, project.plates
    check_export(z, ps)
    src_lo, src_hi = bounds(cfg)
    cols = math.isqrt(count - 1) + 1
    width, height = [src_hi[i] - src_lo[i] for i in range(2)]
    members = set(z.namelist())

    def one(p, dest):
        base = support_configs if cfg.get('enable_support') in ('1', True) else configs
        dst_lo, dst_hi = bounds(base)
        remap = {v: i + 1 for i, v in enumerate(p['used'])}
        out_cfg = material_config(base, p['used'], colors, profiles, profile_settings)
        idx = p['number'] - 1
        dx = (dst_lo[0] + dst_hi[0] - src_lo[0] - src_hi[0]) / 2 - (idx % cols) * width * 1.2
        dy = (dst_lo[1] + dst_hi[1] - src_lo[1] - src_hi[1]) / 2 + (idx // cols) * height * 1.2
        so = copy.deepcopy(main)
        res = so.find('{*}resources')
        for o in list(res):
            if o.tag.endswith('}object') and o.get('id') not in p['dependencies']:
                res.remove(o)
        b = so.find('{*}build')
        for child in list(b):
            b.remove(child)
        for _, item in p['pairs']:
            new = copy.deepcopy(item)
            translate(new, dx, dy)
            b.append(new)
        mo = ET.Element(original.tag, original.attrib)
        for o in original.findall('object'):
            if o.get('id') not in p['objects']:
                continue
            c = copy.deepcopy(o)
            for m in c.findall('.//metadata'):
                key = m.get('key')
                v = m.get('value')
                if (
                    key not in ('extruder', 'support_filament', 'support_interface_filament')
                    or v == '0'
                ):
                    continue
                if not p['support'] and key != 'extruder':
                    m.set('value', '0')
                    continue
                m.set('value', str(remap[int(v)]))
            mo.append(c)
        plate = copy.deepcopy(p['node'])
        for el in plate.findall('metadata'):
            key = el.get('key', '')
            if key.startswith('filament_') or key in (
                'gcode_file',
                'gcode_md5',
                'bed_type',
                'thumbnail_file',
                'thumbnail_no_light_file',
                'top_file',
                'pick_file',
            ):
                plate.remove(el)
        meta_set(plate, 'plater_id', 1)
        meta_set(plate, 'filament_map_mode', 'Auto For Flush')
        meta_set(plate, 'filament_maps', '1 1 1 1')
        # A split file has zero-based instance indices local to the kept object.
        instances = defaultdict(int)
        for m in plate.findall('model_instance'):
            k = metas(m)['object_id']
            meta_set(m, 'instance_id', instances[k])
            instances[k] += 1
        mo.append(plate)
        for k in ('support_filament', 'support_interface_filament'):
            original_choice = int(cfg.get(k, '0')) if p['support'] else 0
            out_cfg[k] = str(remap[original_choice]) if original_choice else '0'
        files = {}
        apply_layer_settings(project, [p], out_cfg, files)
        files.update(_tool_change_file([p], out_cfg, remap))
        files.update(
            {
                MAIN: paint_in(tree(so), remap)[0],
                MODELS: tree(mo),
                SLICE: slice_header,
                PROJECT: json.dumps(out_cfg, ensure_ascii=False, indent=2).encode(),
            }
        )
        for key, stem in [
            ('thumbnail_file', 'plate'),
            ('thumbnail_no_light_file', 'plate_no_light'),
            ('top_file', 'top'),
            ('pick_file', 'pick'),
        ]:
            original_path = metas(p['node']).get(key, '')
            if (
                original_path in members
                and original_path.startswith('Metadata/')
                and original_path.endswith('.png')
            ):
                dest_path = f'Metadata/{stem}_1.png'
                files[dest_path] = z.read(original_path)
                meta_set(plate, key, dest_path)
        files[MODELS] = tree(mo)
        if RELS in members:
            relationship = xml(z, RELS)
            for node in list(relationship):
                target = node.get('Target', '')
                path = (
                    target.lstrip('/')
                    if target.startswith('/')
                    else posixpath.normpath(posixpath.join('3D', target))
                )
                if path not in p['mesh_omissions']:
                    relationship.remove(node)
            namespace = relationship.tag.split('}')[0].lstrip('{')
            for child in relationship.iter():
                child.tag = child.tag.rsplit('}', 1)[-1]
            relationship.set('xmlns', namespace)
            files[RELS] = tree(relationship)
        with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=4) as new:
            for name, data in files.items():
                new.writestr(name, data)
            for name, omitted in sorted(p['mesh_omissions'].items()):
                data = without_objects(z.read(name), omitted)
                new.writestr(name, paint_in(data, remap)[0])
            for name in sorted(members):
                if keep_resource(name):
                    new.writestr(name, z.read(name))
        return remap

    summary = []
    if len(ps) == 1:
        p = ps[0]
        remap = one(p, output)
        return [{"name": p['name'], "mapping": remap}]
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED) as bundle:
        for p in ps:
            buffer = io.BytesIO()
            remap = one(p, buffer)
            name = f"Plate-{p['number']:02}-{p['slug'] or 'U1'}.3mf"
            bundle.writestr(name, buffer.getvalue())
            summary.append({"file": name, "name": p['name'], "mapping": remap})
        desc = [
            'Snapmaker U1 projects by plate',
            'Open each .3mf in Snapmaker Orca and slice it there. Do not reuse Bambu G-code.',
            'Numbers below are project slots, not which spool is already loaded in the printer.',
            '',
        ]
        for m in summary:
            desc.extend(
                [
                    m['file'],
                    ', '.join(
                        f"Bambu {k} -> U1 {v} ({colors[str(k)]['color']} {colors[str(k)]['type']})"
                        for k, v in m['mapping'].items()
                    ),
                    '',
                ]
            )
        bundle.writestr('Filament-map.txt', '\n'.join(desc))
    return summary


# Snapmaker Orca 2.4.2 U1 filament presets. Older templates omit this field.
ADHESION = 'filament_adhesiveness_category'
U1_CATEGORIES = {'PLA': '100', 'ABS': '200', 'PETG': '300', 'PETG-HF': '300', 'TPU': '600'}


def _adhesion_categories(options, profile_cfg):
    """The prime tower needs a category for every logical slot, including padding."""
    categories = U1_CATEGORIES.copy()
    if profile_cfg:
        types = profile_cfg['filament_type']
        values = profile_cfg.get(ADHESION)
        if isinstance(values, list) and len(values) == len(types):
            for kind, value in zip(types, values):
                if re.fullmatch(r'[0-9]{1,5}', str(value)):
                    categories[kind] = str(value)
    try:
        return [categories[o['type']] for o in options]
    except KeyError as exc:
        raise Unsupported(f"Missing U1 filament adhesion category for {exc.args[0]}.") from None


MATERIAL_KEYS = {
    'required_nozzle_HRC',
    'activate_air_filtration',
    'activate_chamber_temp_control',
    'adaptive_pressure_advance',
    'adaptive_pressure_advance_bridges',
    'adaptive_pressure_advance_model',
    'adaptive_pressure_advance_overhangs',
    'additional_cooling_fan_speed',
    'chamber_temperature',
    'close_fan_the_first_x_layers',
    'complete_print_exhaust_fan_speed',
    'dont_slow_down_outer_wall',
    'during_print_exhaust_fan_speed',
    'enable_overhang_bridge_fan',
    'enable_pressure_advance',
    'fan_cooling_layer_time',
    'fan_max_speed',
    'fan_min_speed',
    'full_fan_speed_layer',
    'idle_temperature',
    'internal_bridge_fan_speed',
    'ironing_fan_speed',
    'nozzle_temperature',
    'nozzle_temperature_initial_layer',
    'nozzle_temperature_range_high',
    'nozzle_temperature_range_low',
    'overhang_fan_speed',
    'overhang_fan_threshold',
    'pellet_flow_coefficient',
    'pressure_advance',
    'reduce_fan_stop_start_freq',
    'slow_down_for_layer_cooling',
    'slow_down_layer_time',
    'slow_down_min_speed',
    'support_material_interface_fan_speed',
    'temperature_vitrification',
}


def material_config(base, order, colours, profiles, profile_cfg):
    """Remap material vectors while keeping the printer's four physical tool settings."""
    options = [colours[str(i)] for i in order]
    options.extend([{'color': '#FFFFFF', 'type': 'PLA'}] * max(0, MAX_TOOLS - len(options)))
    config = copy.deepcopy(base)
    base_size = len(base['filament_type'])
    profile_types = profile_cfg['filament_type'] if profile_cfg else []
    for key, v in list(config.items()):
        if not (
            isinstance(v, list)
            and len(v) == base_size
            and (key.startswith('filament_') or key in MATERIAL_KEYS or '_plate_temp' in key)
        ):
            continue
        vals = profile_cfg.get(key) if profile_cfg else None
        config[key] = [
            vals[profile_types.index(x['type'])]
            if isinstance(vals, list) and len(vals) == len(profile_types) and x['type'] in profile_types
            else v[i % len(v)]
            for i, x in enumerate(options)
        ]
    config['filament_colour'] = [o['color'][:7].upper() + 'FF' for o in options]
    config['filament_type'] = [o['type'] for o in options]
    config['filament_settings_id'] = [profiles[o['type']] for o in options]
    # A singleton default makes Orca plan category 0 for later slots but look
    # up category 100 when emitting tool changes, silently skipping switches.
    config[ADHESION] = _adhesion_categories(options, profile_cfg)
    return config


def convert_combined(
    z, dest, base, slice_header, colours, profiles, profile_cfg=None, application=None, *, project=None
):
    """Keep the logical palette across plates. Return expected slots for native checks."""
    if project is None:
        project = read_project(z)
    else:
        # Translating build items in place would move them again on the next export.
        # Copy the project and its instance references together, sharing read-only meshes.
        resources = project.main.find('{*}resources')
        project = copy.deepcopy(project, {id(resources): resources})
    original, main, src = project.models, project.main, project.config
    count, ps = project.count, project.plates
    check_export(z, ps)
    order = range(1, len(project.filaments) + 1)
    size = max(MAX_TOOLS, len(order))
    config = material_config(base, order, colours, profiles, profile_cfg)
    config['enable_support'] = '1' if src.get('enable_support') in ('1', True) else '0'
    for key in ('support_filament', 'support_interface_filament'):
        original_choice = int(src.get(key, '0')) if any(p['support'] for p in ps) else 0
        config[key] = str(original_choice)
    matrix = src.get('flush_volumes_matrix')
    if (
        isinstance(matrix, list)
        and len(matrix) == len(order) ** 2
        and all(re.fullmatch(r'\d+(?:\.\d+)?', str(x)) for x in matrix)
    ):
        config['flush_volumes_matrix'] = [
            str(matrix[i * len(order) + j])
            if i < len(order) and j < len(order)
            else '0'
            if i == j
            else '140'
            for i in range(size)
            for j in range(size)
        ]
    else:
        config['flush_volumes_matrix'] = [
            '0' if i == j else '140' for i in range(size) for j in range(size)
        ]
    config['flush_volumes_vector'] = ['140'] * (2 * size)

    slo, shi = bounds(src)
    dlo, dhi = bounds(config)
    dw, dh = [(dhi[i] - dlo[i]) - (shi[i] - slo[i]) for i in range(2)]
    dx, dy = [(dlo[i] + dhi[i] - slo[i] - shi[i]) / 2 for i in range(2)]
    cols = math.isqrt(count - 1) + 1
    for p in ps:
        i = p['number'] - 1
        offset = (dx + (i % cols) * dw * 1.2, dy - (i // cols) * dh * 1.2)
        for _, el in p['pairs']:
            translate(el, *offset)
    for plate in original.findall('plate'):
        for m in plate.findall('metadata'):
            key = m.get('key', '')
            if key.startswith('filament_') or key in ('gcode_file', 'gcode_md5', 'bed_type'):
                plate.remove(m)
        meta_set(plate, 'filament_map_mode', 'Auto For Flush')
        meta_set(plate, 'filament_maps', ' '.join(['1'] * size))
    supported_objects = set().union(*(p['objects'] for p in ps if p['support']))
    for obj in original.findall('object'):
        if metas(obj).get('extruder', '0') == '0':
            meta_set(obj, 'extruder', 1)
        if obj.get('id') not in supported_objects:
            for m in obj.iter('metadata'):
                if m.get('key') in ('support_filament', 'support_interface_filament'):
                    m.set('value', '0')
    for node in original.findall('assemble'):
        original.remove(node)
    if application:
        for m in main.findall('{*}metadata'):
            if m.get('name') == 'Application':
                m.text = application
    replacements = {}
    apply_layer_settings(project, ps, config, replacements)
    replacements.update(_tool_change_file(ps, config))
    replacements.update(
        {
            MAIN: tree(main),
            MODELS: tree(original),
            SLICE: slice_header,
            PROJECT: json.dumps(config, ensure_ascii=False, indent=2).encode(),
        }
    )
    with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=4) as target:
        for path, data in replacements.items():
            target.writestr(path, data)
        for path in z.namelist():
            if path in replacements:
                continue
            elif (
                (path.startswith('3D/') and path.endswith('.model'))
                or path == RELS
                or keep_resource(path)
                or (path.startswith('Metadata/') and path.endswith('.png'))
            ):
                target.writestr(path, z.read(path))
    return {p['number']: set(p['used']) for p in ps}
