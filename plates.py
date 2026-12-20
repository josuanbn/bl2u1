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
from dataclasses import dataclass
from xml.parsers import expat

PROJECT = 'Metadata/project_settings.config'
MODELS = 'Metadata/model_settings.config'
SLICE = 'Metadata/slice_info.config'
MAIN = '3D/3dmodel.model'
RELS = '3D/_rels/3dmodel.model.rels'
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


def read_project(z):
    """Resolve build instances and compute the logical slots used on each plate."""
    archive_check(z)
    cfg = settings(z)
    filaments = palette(cfg)
    zroot = xml(z, MODELS)
    main = xml(z, MAIN)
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
        used = set()
        for k in ids:
            o = obj[k]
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
                'support': support,
                'slug': slug,
            }
        )
    if not result or len(total) != sum(map(len, instances.values())):
        raise Unsupported("Some build objects aren't assigned to a supported plate.")
    if any(x > len(filaments) for p in result for x in p['used']):
        raise Unsupported("A plate references a missing project filament.")
    return Project(zroot, main, cfg, len(ps), result, filaments)


def inspect(z):
    project = read_project(z)
    return project.filaments, [{k: p[k] for k in ('number', 'name', 'used')} for p in project.plates]


def check_export(z, ps):
    for path in z.namelist():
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
    nums = list(map(float, fields))
    if len(nums) != 12 or not all(math.isfinite(v) for v in nums):
        raise Unsupported("Invalid geometry transform.")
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
        files = {
            MAIN: paint_in(tree(so), remap)[0],
            MODELS: tree(mo),
            SLICE: slice_header,
            PROJECT: json.dumps(out_cfg, ensure_ascii=False, indent=2).encode(),
        }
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


# Logical project slots exceed the U1's four physical toolheads. Group the
# colours needed together at the front before reverting to the source order.
# Some Snapmaker Orca releases collapse colours when slicing multi-plate
# projects with gaps in a plate's active slot indices.
def combined_order(plate_sets, all_slots):
    groups = sorted(
        {tuple(sorted(s)) for s in plate_sets if len(s) > 1},
        key=lambda s: (len(s), -sum(set(s) <= set(t) for t in plate_sets), s),
    )
    return list(dict.fromkeys([s for group in groups for s in group] + list(all_slots)))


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
    return config


def convert_combined(
    z, dest, base, slice_header, colours, profiles, profile_cfg=None, application=None, *, project=None
):
    """Keep the logical palette across plates. Return expected slots for native checks."""
    project = project or read_project(z)
    original, main, src = project.models, project.main, project.config
    count, ps = project.count, project.plates
    check_export(z, ps)
    order = combined_order([p['used'] for p in ps], range(1, len(project.filaments) + 1))
    remap = {old: i + 1 for i, old in enumerate(order)}
    size = max(MAX_TOOLS, len(order))
    config = material_config(base, order, colours, profiles, profile_cfg)
    config['enable_support'] = '1' if src.get('enable_support') in ('1', True) else '0'
    for key in ('support_filament', 'support_interface_filament'):
        original_choice = int(src.get(key, '0')) if any(p['support'] for p in ps) else 0
        config[key] = str(remap[original_choice]) if original_choice else '0'
    matrix = src.get('flush_volumes_matrix')
    if (
        isinstance(matrix, list)
        and len(matrix) == len(order) ** 2
        and all(re.fullmatch(r'\d+(?:\.\d+)?', str(x)) for x in matrix)
    ):
        config['flush_volumes_matrix'] = [
            str(matrix[(order[i] - 1) * len(order) + order[j] - 1])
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
        for m in obj.findall('.//metadata'):
            key = m.get('key')
            if key not in ('extruder', 'support_filament', 'support_interface_filament'):
                continue
            raw = m.get('value', '0')
            if raw == '0':
                if key == 'extruder' and m in obj.findall('metadata'):
                    m.set('value', str(remap[1]))
                continue
            if key != 'extruder' and obj.get('id') not in supported_objects:
                m.set('value', '0')
            else:
                m.set('value', str(remap[int(raw)]))
        if obj.find('metadata[@key="extruder"]') is None:
            meta_set(obj, 'extruder', remap[1])
    for node in original.findall('assemble'):
        original.remove(node)
    if application:
        for m in main.findall('{*}metadata'):
            if m.get('name') == 'Application':
                m.text = application
    replacements = {
        MAIN: paint_in(tree(main), remap)[0],
        MODELS: tree(original),
        SLICE: slice_header,
        PROJECT: json.dumps(config, ensure_ascii=False, indent=2).encode(),
    }
    with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=4) as target:
        for path, data in replacements.items():
            target.writestr(path, data)
        for path in z.namelist():
            if path in replacements:
                continue
            elif path.startswith('3D/') and path.endswith('.model'):
                target.writestr(path, paint_in(z.read(path), remap)[0])
            elif (
                path == RELS
                or keep_resource(path)
                or (path.startswith('Metadata/') and path.endswith('.png'))
            ):
                target.writestr(path, z.read(path))
    return {p['number']: {remap[s] for s in p['used']} for p in ps}
