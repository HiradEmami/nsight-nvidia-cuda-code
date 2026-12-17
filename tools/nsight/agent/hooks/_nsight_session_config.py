# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The session config: `.nsight/session.yaml`, its schema, and the session spec it is built from.

One module for every reader and writer: `nsight-session-config` (in the agent image and on the
host), the hooks, and `nsight session create`. Stdlib only — the host's python has no YAML
library — so the file format is the YAML subset `parse_yaml` reads and `dump_yaml` writes:
block mappings, block lists of scalars, plain / single- / double-quoted scalars, `|` and `>`
block scalars, `[]` / `{}` for empty collections, and comments.

Every config field names who may write it and when it freezes:
  agent     — `nsight-session-config set` in the session, until the baseline seed; the operator
              (host side) at any time
  operator  — only the operator (spec, flags, or host-side `nsight session config set`)
The operator's limits (`limits.max_cycles`, `limits.cost_usd.<meter>`) are fields too, but kept
in the host record ($NSIGHT_HOME/sessions/<name>/host.json, libexec/nsight_hostrec.py), never here:
`nsight-session-config` writes them there on the host, and refuses them in the session.
After the seed every write appends a `config` event to the ledger, so the ledger always
holds the hash of the file the session runs under; a file whose hash differs was written
around the tool.
"""
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

# The core modules shared with the host (nsight_pricing, nsight_jobs, nsight_integrations) sit beside this
# module where the host installs it, beside hooks/ in the agent image (/usr/local/libexec/nsight),
# and in libexec/ in the repository. The hook library imports them once this module has put
# their directory on sys.path.
_HERE = Path(__file__).resolve().parent
LIBEXEC = next((d for d in (_HERE, _HERE.parent, _HERE.parent.parent / 'libexec')
                if (d / 'nsight_pricing.py').is_file()), None)
if LIBEXEC is not None and str(LIBEXEC) not in sys.path[:2]:
    sys.path.insert(1, str(LIBEXEC))  # ahead of site-packages: no other copy shadows them
import nsight_pricing  # noqa: E402

SCHEMA_VERSION = 1


_SCANS = {}


def installed(side='names'):
    """The installed integrations (nsight_integrations; SIDE says which side's files are checked):
    the libexec beside this module on the host, beside hooks/ in the agent image, or the source
    tree's. None are found where the registry is not. Scanned once per process, on first use."""
    if side not in _SCANS:
        _SCANS[side] = _scan(side)
    return _SCANS[side]


def _scan(side):
    if LIBEXEC is None or not (LIBEXEC / 'nsight_integrations.py').is_file():
        return None
    try:
        import nsight_integrations
        return nsight_integrations.discover(nsight_integrations.default_roots(LIBEXEC), side=side)
    except Exception:  # an unreadable registry leaves no substrate kinds
        return None


def _detects_gpu(kind):
    """Whether the substrate of this kind finds its own GPU, so a spec need not name one."""
    found = installed()
    item = found.substrate_for(kind) if found else None
    return bool(item and item.detects_gpu)


def kinds():
    """The substrate kinds installed integrations add, sorted."""
    found = installed()
    return tuple(sorted(s.kind for s in found.substrates())) if found else ()


CONFIG_REL = Path('.nsight/session.yaml')
EVENTS_REL = Path('.nsight/events.jsonl')


class ConfigError(ValueError):
    """A value, file or request the schema refuses. The message names the legal move."""


class FlagError(ConfigError):
    """A command-line flag the schema refuses: a usage error, its message naming the flag."""


# ── YAML subset ───────────────────────────────────────────────────────────────

_KEY = re.compile(r'([A-Za-z0-9_][A-Za-z0-9_.-]*):(?:\s+|$)')
_NULL = ('', '~', 'null', 'Null', 'NULL')
_TRUE = ('true', 'True', 'TRUE', 'yes', 'Yes', 'YES', 'on', 'On', 'ON')
_FALSE = ('false', 'False', 'FALSE', 'no', 'No', 'NO', 'off', 'Off', 'OFF')
_INT = re.compile(r'[-+]?(0|[1-9][0-9_]*)$')
_FLOAT = re.compile(r'[-+]?([0-9][0-9_]*)?\.[0-9_]*([eE][-+][0-9]+)?$')


def _resolve_plain(text):
    if text in _NULL:
        return None
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    if _INT.match(text):
        return int(text.replace('_', ''))
    if _FLOAT.match(text) and any(c.isdigit() for c in text):
        return float(text.replace('_', ''))
    return text


class _Lines:
    def __init__(self, text):
        self.raw = text.splitlines()
        if self.raw and self.raw[0].strip() == '---':
            self.raw[0] = ''

    def indent(self, i):
        line = self.raw[i]
        stripped = line.lstrip(' ')
        if stripped.startswith('\t'):
            raise ConfigError(f'line {i + 1}: indent with spaces, not tabs')
        return len(line) - len(stripped)

    def content(self, i):
        return self.raw[i].strip()

    def skip(self, i):
        """The next line at or after i that holds content."""
        while i < len(self.raw):
            text = self.content(i)
            if text and not text.startswith('#'):
                return i
            i += 1
        return i


def _scalar(text, lineno):
    """A flow scalar from the rest of a line, trailing comment removed."""
    if text.startswith('"'):
        end, i = None, 1
        while i < len(text):
            if text[i] == '\\':
                i += 2
                continue
            if text[i] == '"':
                end = i
                break
            i += 1
        if end is None:
            raise ConfigError(f'line {lineno}: unterminated double-quoted string')
        _after(text[end + 1:], lineno)
        try:
            return json.loads(text[:end + 1])
        except ValueError:
            raise ConfigError(f'line {lineno}: bad escape in double-quoted string')
    if text.startswith("'"):
        i, out = 1, []
        while True:
            j = text.find("'", i)
            if j < 0:
                raise ConfigError(f'line {lineno}: unterminated single-quoted string')
            out.append(text[i:j])
            if text[j + 1:j + 2] == "'":
                out.append("'")
                i = j + 2
                continue
            _after(text[j + 1:], lineno)
            return ''.join(out)
    if text in ('[]', '{}'):
        return [] if text == '[]' else {}
    if text[:1] in '[{&*!%@`':
        raise ConfigError(f'line {lineno}: {text[:1]!r} starts a YAML form this file does not '
                          'support; write a block list or quote the value')
    cut = re.search(r'\s#', text)
    if cut:
        text = text[:cut.start()]
    text = text.rstrip()
    if ': ' in text or text.endswith(':'):
        raise ConfigError(f'line {lineno}: quote a value that contains ": "')
    return _resolve_plain(text)


def _after(rest, lineno):
    rest = rest.strip()
    if rest and not rest.startswith('#'):
        raise ConfigError(f'line {lineno}: unexpected text after a quoted string')


class _Parser:
    def __init__(self, text):
        self.l = _Lines(text)

    def document(self):
        i = self.l.skip(0)
        if i >= len(self.l.raw):
            return {}
        value, i = self.node(i, self.l.indent(i))
        i = self.l.skip(i)
        if i < len(self.l.raw):
            raise ConfigError(f'line {i + 1}: unexpected indentation')
        return value

    def node(self, i, ind):
        if ind > 2 * _YAML_DEPTH_MAX:  # a config is a few levels deep; this one is not
            raise ConfigError(f'line {i + 1}: nested deeper than {_YAML_DEPTH_MAX} levels')
        text = self.l.content(i)
        if text == '-' or text.startswith('- '):
            return self.seq(i, ind)
        return self.map(i, ind)

    def map(self, i, ind):
        out = {}
        while True:
            i = self.l.skip(i)
            if i >= len(self.l.raw) or self.l.indent(i) < ind:
                return out, i
            if self.l.indent(i) > ind:
                raise ConfigError(f'line {i + 1}: unexpected indentation')
            text = self.l.content(i)
            m = _KEY.match(text)
            if not m:
                raise ConfigError(f'line {i + 1}: expected "key: value"')
            key, rest = m.group(1), text[m.end():]
            if key in out:
                raise ConfigError(f'line {i + 1}: duplicate key {key!r}')
            out[key], i = self.value(rest, i, ind, allow_same_indent_seq=True)

    def seq(self, i, ind):
        out = []
        while True:
            i = self.l.skip(i)
            if i >= len(self.l.raw) or self.l.indent(i) < ind:
                return out, i
            if self.l.indent(i) > ind:
                raise ConfigError(f'line {i + 1}: unexpected indentation')
            text = self.l.content(i)
            if not (text == '-' or text.startswith('- ')):
                return out, i
            rest = text[1:].strip()
            if _KEY.match(rest) and not rest[:1] in '"\'':
                raise ConfigError(f'line {i + 1}: list items are plain values, not mappings')
            value, i = self.value(rest, i, ind, allow_same_indent_seq=False)
            out.append(value)

    def value(self, rest, i, ind, allow_same_indent_seq):
        """The value whose text starts at `rest` on line i; returns (value, next line)."""
        if rest[:1] in '|>' and re.fullmatch(r'[|>][-]?\s*(#.*)?', rest):
            return self.block(rest[0], rest[1:2] == '-', i, ind)
        if rest and not rest.startswith('#'):
            return _scalar(rest, i + 1), i + 1
        j = self.l.skip(i + 1)
        if j < len(self.l.raw):
            child = self.l.indent(j)
            text = self.l.content(j)
            if child > ind:
                return self.node(j, child)
            if allow_same_indent_seq and child == ind and (text == '-' or text.startswith('- ')):
                return self.seq(j, ind)
        return None, i + 1

    def block(self, style, strip, i, ind):
        lines, j = [], i + 1
        while j < len(self.l.raw):
            line = self.l.raw[j]
            if line.strip() and self.l.indent(j) <= ind:
                break
            lines.append(line)
            j += 1
        while lines and not lines[-1].strip():
            lines.pop()
        body = [ln for ln in lines if ln.strip()]
        if not body:
            return '', j
        cut = min(len(ln) - len(ln.lstrip(' ')) for ln in body)
        lines = [ln[cut:] if ln.strip() else '' for ln in lines]
        if style == '|':
            text = '\n'.join(lines)
        else:
            paragraphs, current = [], []
            for ln in lines:
                if ln:
                    current.append(ln)
                else:
                    paragraphs.append(' '.join(current))
                    current = []
            paragraphs.append(' '.join(current))
            text = '\n'.join(paragraphs)
        return (text if strip else text + '\n'), j


_YAML_DEPTH_MAX = 32


def parse_yaml(text):
    """The mapping a YAML document in the supported subset holds."""
    value = _Parser(text).document()
    if not isinstance(value, dict):
        raise ConfigError('the document must be a mapping of "key: value" lines')
    return value


_PLAIN_SAFE = re.compile(r'[A-Za-z0-9_./$(<"\'-][^\n#]*$')


def _dump_scalar(value):
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)
    if (_PLAIN_SAFE.match(text) and text == text.strip() and text[0] not in '"\''
            and ': ' not in text and not text.endswith(':') and _resolve_plain(text) == text):
        return text
    return json.dumps(text, ensure_ascii=False)


def dump_yaml(data, indent=0):
    """YAML text for nested mappings of scalars and lists of scalars, in insertion order."""
    pad = ' ' * indent
    out = []
    for key, value in data.items():
        if isinstance(value, dict):
            if value:
                out.append(f'{pad}{key}:')
                out.append(dump_yaml(value, indent + 2).rstrip('\n'))
            else:
                out.append(f'{pad}{key}: {{}}')
        elif isinstance(value, list):
            if value:
                out.append(f'{pad}{key}:')
                out.extend(f'{pad}  - {_dump_scalar(v)}' for v in value)
            else:
                out.append(f'{pad}{key}: []')
        else:
            out.append(f'{pad}{key}: {_dump_scalar(value)}')
    return '\n'.join(out) + '\n'


# ── schema ────────────────────────────────────────────────────────────────────

def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f'{field} must be non-empty text')
    return value.strip()


def _command(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f'{field} must be a command (or `none` for build)')
    return value.strip()


def _text_list(value, field):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f'{field} must be a list of non-empty text items')
    return [v.strip() for v in value]


def _kind(value, field):
    if value not in kinds():
        raise ConfigError(f'{field} must be one of {", ".join(kinds())}; got {value!r}')
    return value


def _gpu(value, field):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise ConfigError(f'{field} must be a GPU name such as h100')
    value = value.strip().lower()
    if not re.fullmatch(r'[a-z0-9][a-z0-9._-]*', value):
        raise ConfigError(f'{field} must be a short GPU name (letters, digits, . _ -), e.g. h200')
    return value


def _image(value, field):
    if not isinstance(value, str) or not value.strip() or any(c.isspace() for c in value.strip()):
        raise ConfigError(f'{field} must be an image reference with no spaces')
    return value.strip()


def _positive(value, field, integer=False):
    if isinstance(value, str):
        try:
            value = int(value) if integer else float(value)
        except ValueError:
            pass
    ok = isinstance(value, int) if integer else isinstance(value, (int, float))
    if isinstance(value, bool) or not ok or value <= 0:
        raise ConfigError(f'{field} must be a positive {"integer" if integer else "number"}')
    if not integer and float(value).is_integer():
        value = int(value)
    return value


def _count(value, field):
    return _positive(value, field, integer=True)


class Field:
    def __init__(self, path, check, writer, flag, help):
        self.path, self.check, self.writer, self.flag, self._help = path, check, writer, flag, help

    @property
    def help(self):
        """The help line; a callable one is built when read (the installed kinds)."""
        return self._help() if callable(self._help) else self._help


# The config's fields, in file order.
FIELDS = [
    Field('commands.build', _command, 'agent', '--build',
          'build command, run before the gate; `none` when there is nothing to build'),
    Field('commands.gate', _command, 'agent', '--gate',
          'correctness gate; exit 0 and every declared output present means pass'),
    Field('commands.bench', _command, 'agent', '--bench',
          'workload to measure, when the gate is not the measurement'),
    Field('constraints', _text_list, 'agent', '--constraint',
          'guardrails every acting role honors (repeatable)'),
    Field('substrate.kind', _kind, 'agent', None,
          lambda: 'where GPU work runs: ' + ', '.join(kinds())),
    Field('substrate.gpu', _gpu, 'agent', None, 'the pinned GPU, a short lower-case name'),
    Field('environment', _image, 'operator', '--environment',
          'the registry image every job runs in'),
]


FIELD = {f.path: f for f in FIELDS}
LIST_FIELDS = ('constraints',)

# The operator's limits. They are kept in the host record ($NSIGHT_HOME/sessions/<name>/host.json,
# nsight_hostrec), never in session.yaml; `limits.cost_usd.<meter>` is one field per meter.
def _cap(value, field):
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            pass
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not 0 <= value <= nsight_pricing.MAX_COST_CAP:  # NaN and inf fail the comparison
        raise ConfigError(f'{field} must be a number from 0 to {nsight_pricing.MAX_COST_CAP:g} (USD)')
    return int(value) if float(value).is_integer() else value


LIMIT_FIELDS = [
    Field('limits.max_cycles', _count, 'operator', '--max-cycles',
          'ceiling on cycles started after the baseline (in the host record)'),
    Field('limits.cost_usd.<meter>', _cap, 'operator', '--cost-budget',
          "budget for one meter's spend, USD (in the host record; the flag takes <meter>=<usd>)"),
]


def limit_key(path):
    """The host record's key for a limit field ('max_cycles' or 'cost_usd.<meter>'), or None."""
    if path == 'limits.max_cycles':
        return 'max_cycles'
    prefix = 'limits.cost_usd.'
    if isinstance(path, str) and path.startswith(prefix) \
            and nsight_pricing.METER_RE.fullmatch(path[len(prefix):]):
        return path[len('limits.'):]
    return None


UNDECLARED = 'no installed integration declares this meter'
# The core's own meters: declared whatever integrations are installed.
CORE_METERS = ('inference',)


def declared_meters():
    """The core's meters and the meter names the installed integrations declare, sorted; None
    when the integrations cannot be found (the caller then says nothing)."""
    try:
        found = installed()
        return None if found is None else sorted({*CORE_METERS, *(m.name for m in found.meters())})
    except Exception:
        return None


def undeclared_meter_warning(key):
    """For a host record limit key ('cost_usd.<meter>'): the warning that no installed
    integration declares that meter, or None (it is declared, the key is not a cap, or the
    integrations cannot be found)."""
    if not isinstance(key, str) or not key.startswith('cost_usd.'):
        return None
    meter = key[len('cost_usd.'):]
    if meter in CORE_METERS:
        return None
    declared = declared_meters()
    if declared is None or meter in declared:
        return None
    known = 'the declared meters are ' + ', '.join(declared)
    return (f'warning: no installed integration declares the meter {meter!r} ({known}); the '
            f'budget limits.cost_usd.{meter} is stored and has no effect until an integration '
            'declares that meter')


def mark_undeclared(text):
    """A YAML dump of limits (limits_nested) with each cap of a meter no installed integration
    declares marked by a trailing comment. Unchanged when the integrations cannot be found."""
    declared = declared_meters()
    if declared is None:
        return text
    out = []
    for line in text.split('\n'):
        # a meter name holds no '_': max_cycles and cost_usd never match
        m = re.fullmatch(r'\s*([a-z][a-z0-9-]*): \S.*', line)
        if m and m.group(1) not in declared:
            line += f'  # {UNDECLARED}'
        out.append(line)
    return '\n'.join(out)


def field(path):
    f = FIELD.get(path)
    if f is None and limit_key(path):
        f = LIMIT_FIELDS[0 if path == 'limits.max_cycles' else 1]
    if f is None:
        raise ConfigError(f'{path!r} is not a session config field (fields: '
                          f'{", ".join([*FIELD, *(l.path for l in LIMIT_FIELDS)])}); '
                          'notes and findings go in .nsight/context/')
    return f


def _plain_number(v):
    return int(v) if isinstance(v, float) and v.is_integer() else v


def limits_flat(lim):
    """{field path: value} for a host record's validated limits (nsight_hostrec)."""
    out = {}
    if 'max_cycles' in (lim or {}):
        out['limits.max_cycles'] = lim['max_cycles']
    for meter in sorted((lim or {}).get('cost_usd') or {}):
        out[f'limits.cost_usd.{meter}'] = _plain_number(lim['cost_usd'][meter])
    return out


def limits_nested(lim):
    """A host record's validated limits as the mapping a spec's `limits:` takes."""
    out = {}
    if 'max_cycles' in (lim or {}):
        out['max_cycles'] = lim['max_cycles']
    caps = (lim or {}).get('cost_usd') or {}
    if caps:
        out['cost_usd'] = {m: _plain_number(caps[m]) for m in sorted(caps)}
    return out


def _flatten(data, prefix=''):
    out = {}
    for key, value in data.items():
        path = f'{prefix}{key}'
        if isinstance(value, dict) and path not in FIELD:
            out.update(_flatten(value, path + '.'))
        else:
            out[path] = value
    return out


def _nest(flat):
    out = {}
    for f in FIELDS:
        if f.path not in flat:
            continue
        node = out
        *parents, leaf = f.path.split('.')
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = flat[f.path]
    return out


def validate(flat, where='session.yaml'):
    """Typed values for a flat {path: value}; unknown fields (all of them, named together) and
    bad values are refused. A null value leaves the field unset."""
    unknown = [p for p in flat if p != 'schema' and p not in FIELD]
    if unknown:
        raise ConfigError(
            f'{where}: unknown field{"s" if len(unknown) > 1 else ""} '
            f'{", ".join(repr(p) for p in unknown)}. The file holds {", ".join(FIELD)}; notes '
            'go in .nsight/context/; limits are the operator\'s, set with '
            'nsight session config <name> set limits.<field>')
    out = {}
    for path, value in flat.items():
        if path == 'schema':
            continue
        if value is None:
            continue
        out[path] = FIELD[path].check(value, path)
    return out


def missing_for_seed(flat):
    """The fields the baseline needs that are still unset."""
    need = ['commands.build', 'commands.gate', 'substrate.kind', 'substrate.gpu',
            'environment']
    return [p for p in need if p not in flat]


# ── the config file ───────────────────────────────────────────────────────────

def config_path(root):
    return Path(root) / CONFIG_REL


# Files under the clone are opened from a directory fd, one component at a time, never
# following a symlink: on the host (`nsight session config`, --operator) the clone is the
# agent's to write, and a planted link must not redirect a read or a write. Only `root`
# itself is trusted. A FIFO or device is refused, never opened for blocking I/O.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_FILE = 16 << 20


def _dir_fd(root, parts, create=False):
    if create:
        os.makedirs(str(root), exist_ok=True)  # the trusted root itself (a fresh --into)
    fd = os.open(str(root), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as e:
                raise ConfigError(f'{part} in {root} is not a plain directory ({e.strerror})')
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_file(root, rel, limit=_MAX_FILE):
    """The bytes of the regular file root/rel, reached through plain directories and never
    through a symlink; None when it (or a directory on the way) does not exist. ConfigError
    when a part is not plain or the file is over `limit` bytes."""
    parts = Path(rel).parts
    try:
        d = _dir_fd(root, parts[:-1])
    except FileNotFoundError:
        return None
    try:
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise ConfigError(f'{rel} is not a regular file ({e.strerror})')
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ConfigError(f'{rel} is not a regular file')
            if st.st_size > limit:
                raise ConfigError(f'{rel} is larger than {limit} bytes')
            chunks, left = [], st.st_size
            while left > 0:
                chunk = os.read(fd, left)
                if not chunk:
                    break
                chunks.append(chunk)
                left -= len(chunk)
            return b''.join(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(d)


def _write_atomic(root, rel, text):
    """root/rel replaced by `text`: written to a fresh temp name and renamed over it, so a
    symlink at the name is replaced, never written through."""
    parts = Path(rel).parts
    d = _dir_fd(root, parts[:-1], create=True)
    tmp = f'.{parts[-1]}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp'
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                     dir_fd=d)
        try:
            data = text.encode()
            while data:
                data = data[os.write(fd, data):]
        finally:
            os.close(fd)
        os.replace(tmp, parts[-1], src_dir_fd=d, dst_dir_fd=d)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=d)
            except OSError:
                pass
        os.close(d)


def append_line(root, rel, line):
    """Append the whole of `line` to <root>/<rel>, through plain directories only and never
    following a symlink (the agent can write .nsight/); ConfigError when a part is not plain."""
    parts = Path(rel).parts
    d = _dir_fd(root, parts[:-1], create=True)
    try:
        try:
            fd = os.open(parts[-1], os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                         | os.O_NONBLOCK, 0o644, dir_fd=d)
        except OSError as e:
            raise ConfigError(f'{rel} is not a regular file ({e.strerror})')
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ConfigError(f'{rel} is not a regular file')
            data = line.encode()
            while data:
                data = data[os.write(fd, data):]
        finally:
            os.close(fd)
    finally:
        os.close(d)


def read_config(root):
    """The validated flat config, {} when the file does not exist."""
    path = config_path(root)
    raw = read_file(root, CONFIG_REL)
    if raw is None:
        return {}
    data = parse_yaml(raw.decode(errors='replace'))
    version = data.get('schema', SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ConfigError(f'{path}: schema {version!r}; this tool reads schema {SCHEMA_VERSION}')
    return validate(_flatten(data), str(path))


def render(flat):
    return dump_yaml({'schema': SCHEMA_VERSION, **_nest(flat)})


def write_config(root, flat):
    _write_atomic(root, CONFIG_REL, render(flat))


def file_hash(root):
    raw = read_file(root, CONFIG_REL)
    return hashlib.sha256(raw).hexdigest()[:16] if raw is not None else None


# ── the ledger ────────────────────────────────────────────────────────────────

# An event as _nsight_events.Event defines one, checked with the stdlib: the host reads the ledger
# too, and has no pydantic. tests/test_nsight_events.py holds the two to the same verdicts.
_EVENT_ID = re.compile(r'[0-9a-f]{8}')
_EVENT_TS = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')
_EVENT_REQUIRED = {'id', 'ts', 'role', 'outcome', 'summary'}
_EVENT_OPTIONAL = {'agent_id', 'summary_pointer'}


def is_event(value):
    """True when `value` is an event (_nsight_events.Event): the line rule of every ledger reader."""
    if not isinstance(value, dict):
        return False
    keys = set(value)
    if not _EVENT_REQUIRED <= keys <= _EVENT_REQUIRED | _EVENT_OPTIONAL:
        return False
    if not (isinstance(value['id'], str) and _EVENT_ID.fullmatch(value['id'])
            and isinstance(value['ts'], str) and _EVENT_TS.fullmatch(value['ts'])
            and isinstance(value['role'], str) and value['role']
            and isinstance(value['outcome'], dict)
            and isinstance(value['summary'], list)
            and all(isinstance(line, str) for line in value['summary'])):
        return False
    return all(value.get(k) is None or (isinstance(value[k], str) and value[k])
               for k in _EVENT_OPTIONAL)


def read_ledger(root, rel=EVENTS_REL):
    """The ledger's events: each line that is one (is_event). Anything else is skipped: a
    truncated line a crash mid-append left, or a line written around the hooks (the agent can
    write the file). ConfigError when the file is not a regular file."""
    raw = read_file(root, rel)
    events = []
    if raw is not None:
        for line in raw.decode(errors='replace').splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if is_event(ev):
                events.append(ev)
    return events


def seeded(events):
    return any(ev.get('role') == 'seed' for ev in events)


def recorded_hash(events):
    """The config hash the ledger last recorded (a seed or config event), or None."""
    for ev in reversed(events):
        if ev.get('role') in ('seed', 'config'):
            h = (ev.get('outcome') or {}).get('config_hash')
            if h:
                return h
    return None


def drift(root):
    """True when the session is seeded and the file is not the one the ledger last recorded,
    or cannot be read (not a regular file, or too large)."""
    recorded = recorded_hash(read_ledger(root))
    if not recorded:
        return False
    try:
        return recorded != file_hash(root)
    except ConfigError:
        return True


def _append(root, role, outcome, summary):
    event = {'id': uuid.uuid4().hex[:8],
             'ts': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
             'role': role, 'outcome': outcome, 'summary': summary}
    append_line(root, EVENTS_REL, json.dumps(event) + '\n')


def seed_outcome(root):
    """The config facts the seed event records; ConfigError when the config cannot seed."""
    flat = read_config(root)
    missing = missing_for_seed(flat)
    if missing:
        raise ConfigError('the baseline needs ' + ', '.join(missing) + ' in .nsight/session.yaml; '
                          'set them with nsight-session-config set')
    return {'config_hash': file_hash(root), 'config': flat}


# ── writes ────────────────────────────────────────────────────────────────────

def _check_write(path, operator, events):
    f = field(path)
    if operator:
        return
    if f.writer == 'operator':
        raise ConfigError(f'{path} is the operator\'s field; the operator sets it on the host '
                          f'with `nsight session config <name> set {path} <value>`')
    if seeded(events):
        raise ConfigError(f'{path} is frozen since the baseline; ask the operator, who changes '
                          f'it on the host with `nsight session config <name> set {path} <value>`')


def update(root, changes, operator=False, by=None, check_only=False):
    """Apply {path: value} (a list field takes a list; None unsets) and write the file.
    After the seed, record the change in the ledger. Returns the new flat config. With
    check_only, refuse exactly as a write would, and write nothing."""
    events = read_ledger(root)
    for path in changes:
        if limit_key(path):  # the host record's, written by the operator through nsight_hostrec
            _check_write(path, operator, events)
            raise ConfigError(f'{path} is kept in the host record, not .nsight/session.yaml')
    flat = read_config(root)
    new = dict(flat)
    for path, value in changes.items():
        if value is None:
            new.pop(path, None)
        else:
            new[path] = field(path).check(value, path)
    # A write that leaves a field as it is changes nothing, frozen or not.
    for path in changes:
        if new.get(path) != flat.get(path):
            _check_write(path, operator, events)
    if new == flat or check_only:
        return new
    write_config(root, new)
    if seeded(events):
        diff = {p: [flat.get(p), new.get(p)] for p in sorted(set(flat) | set(new))
                if flat.get(p) != new.get(p)}
        who = by or ('operator' if operator else 'agent')
        _append(root, 'config', {'config_hash': file_hash(root), 'changes': diff, 'by': who},
                [f'    config {p}: {o!r} -> {n!r} ({who})' for p, (o, n) in diff.items()])
    return new


def parse_substrate(value):
    """{'substrate.kind', 'substrate.gpu'} from `kind:gpu` (or a bare kind)."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError('substrate must be <kind>:<gpu>, e.g. %s:h200' % (kinds() or ('kind',))[-1])
    kind, _, gpu = value.strip().partition(':')
    out = {'substrate.kind': _kind(kind.lower(), 'substrate')}
    if gpu:
        out['substrate.gpu'] = _gpu(gpu, 'substrate')
    return out


# ── the session spec ──────────────────────────────────────────────────────────

SPEC_KEYS = {
    'goal': ('objective', 'done_when', 'context', 'context_file'),
    'commands': ('build', 'gate', 'bench'),
    'constraints': None,
    'notes': None,
    'substrate': None,
    'environment': None,
    'limits': None,
}
# What a session cannot start without when the operator will answer no questions. A substrate
# that does not find its own GPU (`detects_gpu`) also needs it named.
# Where the operator's notes files (spec `notes`, --notes) are copied; every role is pointed at them.
NOTES_DIR = '.nsight/notes'
NO_INTAKE_REQUIRED = ('commands.build', 'commands.gate', 'goal.objective', 'goal.done_when', 'substrate.kind')


class Spec:
    """A resolved session spec: config fields, goal, and note files."""

    def __init__(self):
        self.config = {}
        self.limits = {}   # {host record key: value}: max_cycles, cost_usd.<meter>
        self.goal = {}
        self.notes = []

    def missing(self, no_intake):
        if not no_intake:
            return []
        have = set(self.config) | {f'goal.{k}' for k in self.goal}
        need = list(NO_INTAKE_REQUIRED)
        if not _detects_gpu(self.config.get('substrate.kind')):
            need.append('substrate.gpu')
        return [p for p in need if p not in have]


def _read_file(path, what):
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f'{what}: file not found: {path}')
    return p


def load_spec(spec_path=None, flags=None, no_intake=False):
    """Merge a spec file and flag values (flags win) into a validated Spec.

    flags: {'build', 'gate', 'bench', 'constraint': [..], 'goal', 'done_when',
            'goal_context': path, 'notes': [paths], 'substrate', 'environment',
            'max_cycles', 'cost_budget': ['<meter>=<usd>', ..]} — each optional. The limits land
    in spec.limits, for the host record; the rest in spec.config, for session.yaml."""
    flags = flags or {}
    spec = Spec()
    data = {}
    base = Path.cwd()
    if spec_path:
        sp = _read_file(spec_path, '--spec')
        base = sp.resolve().parent
        try:
            data = parse_yaml(sp.read_text())
        except ConfigError as e:
            raise ConfigError(f'{spec_path}: {e}')
    for key in data:
        if key not in SPEC_KEYS:
            raise ConfigError(f'spec: unknown field {key!r} (fields: {", ".join(SPEC_KEYS)})')
    for key in ('goal', 'commands'):
        section = data.get(key) or {}
        if not isinstance(section, dict):
            raise ConfigError(f'spec: {key} must be a mapping')
        for sub in section:
            if sub not in SPEC_KEYS[key]:
                raise ConfigError(f'spec: unknown field {key}.{sub!r} '
                                  f'(fields: {", ".join(SPEC_KEYS[key])})')

    raw = {}
    for sub, value in (data.get('commands') or {}).items():
        raw[f'commands.{sub}'] = value
    if data.get('constraints') is not None:
        raw['constraints'] = data['constraints']
    raw_limits = {}
    limits = data.get('limits') or {}
    if not isinstance(limits, dict):
        raise ConfigError('spec: limits must be a mapping')
    for key, value in limits.items():
        if key == 'max_cycles':
            raw_limits[key] = value
        elif key == 'cost_usd':
            if not isinstance(value, dict):
                raise ConfigError('spec: limits.cost_usd must be a mapping of <meter>: <usd>')
            for meter, usd in value.items():
                raw_limits[f'cost_usd.{meter}'] = usd
        else:
            raise ConfigError(f'spec: unknown field limits.{key!r} (fields: max_cycles, cost_usd)')
    flag_of = {}  # the limits a flag gave, by key: the flag and value that did
    if flags.get('max_cycles') is not None:
        raw_limits['max_cycles'] = flags['max_cycles']
        flag_of['max_cycles'] = f'--max-cycles {flags["max_cycles"]}'
    for item in flags.get('cost_budget') or []:
        meter, sep, usd = item.partition('=')
        if not sep:
            raise FlagError(f'--cost-budget takes <meter>=<usd>: {item!r}')
        raw_limits[f'cost_usd.{meter.strip()}'] = usd.strip()
        flag_of[f'cost_usd.{meter.strip()}'] = f'--cost-budget {item}'
    for key, value in raw_limits.items():
        path = 'limits.' + key
        try:
            if limit_key(path) is None:
                raise ConfigError(f'spec: {path!r} is not a limit (limits.max_cycles, '
                                  'limits.cost_usd.<meter>, a meter being [a-z][a-z0-9-]{1,31})')
            if value is not None:
                spec.limits[key] = field(path).check(value, path)
        except ConfigError as e:
            if key in flag_of:
                raise FlagError(f'{flag_of[key]}: {e}') from None
            raise
    sub = data.get('substrate')
    if isinstance(sub, dict):
        for k, v in sub.items():
            if k not in ('kind', 'gpu'):
                raise ConfigError(f'spec: unknown field substrate.{k!r} (fields: kind, gpu)')
            raw[f'substrate.{k}'] = v
    elif sub is not None:
        raw.update(parse_substrate(sub))

    if data.get('environment') is not None:
        raw['environment'] = data['environment']
    for f in FIELDS:
        if f.flag and f.path != 'constraints':
            name = f.flag[2:].replace('-', '_')
            if flags.get(name) is not None:
                raw[f.path] = flags[name]
    if flags.get('constraint'):
        raw['constraints'] = list(flags['constraint'])
    if flags.get('substrate'):
        for k in ('substrate.kind', 'substrate.gpu'):
            raw.pop(k, None)
        raw.update(parse_substrate(flags['substrate']))

    spec.config = validate(raw, 'spec')

    goal = data.get('goal') or {}
    for key in ('objective', 'done_when', 'context'):
        if goal.get(key) is not None:
            spec.goal[key] = _text(goal[key], f'goal.{key}')
    context_file = goal.get('context_file')
    if context_file is not None:
        spec.goal['context'] = _read_file(base / _text(context_file, 'goal.context_file'),
                                          'goal.context_file').read_text().strip()
    if flags.get('goal') is not None:
        spec.goal['objective'] = _text(flags['goal'], '--goal')
    if flags.get('done_when') is not None:
        spec.goal['done_when'] = _text(flags['done_when'], '--done-when')
    if flags.get('goal_context') is not None:
        spec.goal['context'] = _read_file(flags['goal_context'],
                                          '--goal-context').read_text().strip()
    if spec.goal and not ('objective' in spec.goal and 'done_when' in spec.goal):
        raise ConfigError('a goal needs both an objective (--goal) and done_when (--done-when)')

    notes = [base / n for n in _text_list(data.get('notes') or [], 'notes')]
    notes += [Path(n) for n in flags.get('notes') or []]
    names = set()
    for n in notes:
        _read_file(n, 'notes')
        if n.name in names:
            raise ConfigError(f'notes: two files are named {n.name}')
        names.add(n.name)
    spec.notes = notes

    missing = spec.missing(no_intake)
    if missing:
        raise ConfigError('--no-intake needs ' + ', '.join(missing))
    return spec


GOAL_HEADER = """<!-- ORCHESTRATOR-PRIVATE (orchestrator). If you are a subagent, this file is NOT for
you: this goal is not your task. Your sub-task and its done-condition come from
your briefing and your own definition. Do not read further. -->
"""


def goal_text(goal):
    context = goal.get('context') or 'none provided'
    sep = '\n' if '\n' in context else ' '
    return (GOAL_HEADER
            + f'GOAL:      {goal["objective"]}\n'
            + f'DONE_WHEN: {goal["done_when"]}\n'
            + f'CONTEXT:{sep}{context}\n')


def install_spec(spec, root):
    """Write the spec into a fresh session clone: session.yaml, goal.md, and the notes."""
    root = Path(root)
    write_config(root, spec.config)
    if spec.goal:
        _write_atomic(root, '.nsight/goal.md', goal_text(spec.goal))
    if spec.notes:
        for n in spec.notes:
            _write_atomic(root, f'{NOTES_DIR}/{n.name}', n.read_text())  # nsight-lint: ok n is the operator's notes file
