# mini_keyboard.py
# Bounded, immutable CH57x mapping model. Parsing has no hardware or settings
# side effects; raw chords stay separate from optional friendly annotations.
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ruamel.yaml import YAML

MAX_BYTES = 128 * 1024


@dataclass(frozen=True)
class Layer:
    buttons: tuple
    knobs: tuple


@dataclass(frozen=True)
class Snapshot:
    path: str
    data: bytes
    fingerprint: str
    rows: int
    columns: int
    orientation: str
    layers: tuple
    knob_count: int


def read_snapshot(path):
    source = Path(path).expanduser().resolve(strict=True)
    with source.open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    return parse_snapshot(source, data)


def parse_snapshot(path, data):
    data = bytes(data)
    from ruamel.yaml.tokens import AliasToken, AnchorToken, TagToken
    from ruamel.yaml.error import YAMLError
    if len(data) > MAX_BYTES:
        raise ValueError('Mapping exceeds 128 KiB limit')
    yaml = YAML(typ='safe')
    yaml.allow_duplicate_keys = False
    try:
        depth = 0
        for token in yaml.scan(data):
            if isinstance(token, (AliasToken, AnchorToken, TagToken)):
                raise ValueError('YAML tags, anchors and aliases are not supported')
            name = type(token).__name__
            if name in ('BlockMappingStartToken', 'BlockSequenceStartToken', 'FlowMappingStartToken', 'FlowSequenceStartToken'):
                depth += 1
                if depth > 12:
                    raise ValueError('Mapping nesting exceeds limit')
            elif name in ('BlockEndToken', 'FlowMappingEndToken', 'FlowSequenceEndToken'):
                depth -= 1
        cfg = yaml.load(data)
    except (YAMLError, UnicodeError) as exc:
        mark = getattr(exc, 'problem_mark', None)
        where = f' at line {mark.line + 1}' if mark else ''
        raise ValueError('Invalid YAML (check syntax and duplicate keys)' + where) from exc
    if not isinstance(cfg, dict) or set(cfg) != {'orientation', 'rows', 'columns', 'knobs', 'layers'}:
        raise ValueError('Expected orientation, rows, columns, knobs and layers only')
    for key, low, high in (('rows', 1, 12), ('columns', 1, 12), ('knobs', 0, 8)):
        if type(cfg[key]) is not int or not low <= cfg[key] <= high:
            raise ValueError(f'{key} must be an integer from {low} to {high}')
    if cfg['orientation'] not in ('normal', 'upsidedown', 'clockwise', 'counterclockwise'):
        raise ValueError('Unsupported orientation')
    if not isinstance(cfg['layers'], list) or not 1 <= len(cfg['layers']) <= 3:
        raise ValueError('Expected 1 to 3 layers')
    height, width = cfg['rows'], cfg['columns']
    if cfg['orientation'] in ('clockwise', 'counterclockwise'):
        height, width = width, height
    def chord(value):
        if not isinstance(value, str) or not 1 <= len(value) <= 256 or any(ord(c) < 32 or ord(c) > 126 for c in value) or len(value.split(',')) > 5:
            raise ValueError('Chords must be printable ASCII strings, 1–256 characters, at most 5 chords')
    for layer in cfg['layers']:
        if not isinstance(layer, dict) or set(layer) != {'buttons', 'knobs'}:
            raise ValueError('Each layer needs buttons and knobs only')
        buttons, knobs = layer['buttons'], layer['knobs']
        if not isinstance(buttons, list) or len(buttons) != height:
            raise ValueError(f'Expected {height} button rows for this orientation')
        for row in buttons:
            if not isinstance(row, list) or len(row) != width:
                raise ValueError(f'Expected {width} buttons per row')
            for value in row:
                chord(value)
        if not isinstance(knobs, list) or len(knobs) != cfg['knobs']:
            raise ValueError('Knob count does not match knobs')
        for knob in knobs:
            if not isinstance(knob, dict) or set(knob) != {'ccw', 'press', 'cw'}:
                raise ValueError('Each knob needs ccw, press and cw')
            for value in knob.values():
                chord(value)
    layers = tuple(Layer(tuple(tuple(row) for row in layer['buttons']),
                         tuple(tuple(knob[k] for k in ('ccw', 'press', 'cw'))
                               for knob in layer['knobs'])) for layer in cfg['layers'])
    return Snapshot(str(Path(path).resolve()), data, sha256(data).hexdigest(),
                    cfg['rows'], cfg['columns'], cfg['orientation'], layers, cfg['knobs'])


def friendly(chord, labels):
    return labels.get(chord, {'ctrl-c': 'Copy', 'ctrl-v': 'Paste', 'ctrl-a': 'Select all',
                             'ctrl-z': 'Undo', 'ctrl-y': 'Redo', 'ctrl-s': 'Save',
                             'ctrl-x': 'Cut', 'ctrl-f': 'Find', 'win-shift-s': 'Screenshot',
                             'f13': 'User-configurable helper (F13)'}.get(chord, chord))
