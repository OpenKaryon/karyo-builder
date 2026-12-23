# SPDX-License-Identifier: GPL-3.0-or-later
"""Bounded data-only YAML; diagnostics never include configuration values."""
import copy
import math
import os
from pathlib import Path
import re
import stat

import yaml

MAX_BYTES = 1024 * 1024
MAX_TOKENS = 50000
MAX_DEPTH = 48
MAX_SCALAR = 256 * 1024


class DataLoader(yaml.SafeLoader):
    yaml_implicit_resolvers = copy.deepcopy(yaml.SafeLoader.yaml_implicit_resolvers)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise ValueError('YAML mapping required')
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ValueError('YAML mapping keys must be strings')
            if key in result:
                raise ValueError('Duplicate YAML mapping key')
            result[key] = self.construct_object(value_node, deep=deep)
        return result

    def construct_scalar(self, node):
        # JSON writes non-BMP characters as two \u escapes, which PyYAML decodes
        # separately. Join each pair; an unpaired half raises UnicodeError.
        return super().construct_scalar(node).encode('utf-16', 'surrogatepass').decode('utf-16')


# Keep dates, labels such as "on", and version-looking strings predictable.
# Numbers follow the JSON grammar, so times (22:30) and codes (0755) stay text.
# A plain "=" resolves to a YAML 1.1 tag without a safe constructor; keep it text.
_REPLACED_TAGS = {'tag:yaml.org,2002:' + name for name in ('bool', 'timestamp', 'int', 'float', 'value')}
for initial, resolvers in DataLoader.yaml_implicit_resolvers.items():
    DataLoader.yaml_implicit_resolvers[initial] = [item for item in resolvers if item[0] not in _REPLACED_TAGS]
DataLoader.add_implicit_resolver('tag:yaml.org,2002:bool', re.compile(r'^(?:true|false)$'), list('tf'))
DataLoader.add_implicit_resolver('tag:yaml.org,2002:int', re.compile(r'^-?(?:0|[1-9][0-9]*)$'), list('-0123456789'))
# YAML nonfinite literals still resolve to floats so load_yaml can reject them.
DataLoader.add_implicit_resolver('tag:yaml.org,2002:float', re.compile(
    r'^(?:-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][-+]?[0-9]+)?|[eE][-+]?[0-9]+)'
    r'|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$'), list('-+.0123456789'))


def load_yaml(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES or b'\x00' in raw:
        raise ValueError('YAML input exceeds its byte or encoding limits')
    try:
        text = raw.decode('utf-8-sig')
        depth = 0
        for count, token in enumerate(yaml.scan(text, Loader=DataLoader), 1):
            if count > MAX_TOKENS or isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken)):
                raise ValueError('YAML aliases, anchors and explicit tags are unsupported')
            if isinstance(token, (yaml.tokens.BlockMappingStartToken, yaml.tokens.BlockSequenceStartToken,
                                  yaml.tokens.FlowMappingStartToken, yaml.tokens.FlowSequenceStartToken)):
                depth += 1
                if depth > MAX_DEPTH:
                    raise ValueError('YAML nesting exceeds its limit')
            elif isinstance(token, (yaml.tokens.BlockEndToken, yaml.tokens.FlowMappingEndToken, yaml.tokens.FlowSequenceEndToken)):
                depth -= 1
            elif isinstance(token, yaml.tokens.ScalarToken) and len(token.value) > MAX_SCALAR:
                raise ValueError('YAML scalar exceeds its limit')
        value = yaml.load(text, Loader=DataLoader)
    except (UnicodeError, yaml.YAMLError, RecursionError):
        raise ValueError('Invalid data-only UTF-8 YAML') from None

    def check(item):
        if isinstance(item, dict):
            for child in item.values():
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)
        elif type(item) not in (str, int, float, bool, type(None)) or type(item) is float and not math.isfinite(item):
            raise ValueError('YAML values must be finite JSON-compatible data')
    check(value)
    return value


def read_yaml(path, *, private=False):
    path = Path(path)
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_BYTES
            or private and os.name == 'posix' and before.st_mode & 0o077):
        raise ValueError('YAML input requires a bounded regular file with appropriate permissions')
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(descriptor, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode, info.st_nlink)
        if identity(opened) != identity(before):
            raise ValueError('YAML input changed before capture')
        raw = stream.read(MAX_BYTES + 1)
        if identity(os.fstat(stream.fileno())) != identity(before):
            raise ValueError('YAML input changed during capture')
    return load_yaml(raw), raw
