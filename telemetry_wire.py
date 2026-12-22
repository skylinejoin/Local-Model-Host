"""Bounded JSON telemetry messages. No pickle, cache refresh or remote commands."""
from dataclasses import asdict, fields, replace
import json
import math
from types import MappingProxyType

from policy import Evidence, Reading, Quality, Snapshot, HOST_FIELDS, GPU_FIELDS
from telemetry import HOST_TTL_NS, GPU_TTL_NS
from telemetry_cupti import SOURCE as CUPTI_SOURCE

VERSION = 1
MAX_FRAME = 8192
READING_KEYS = {f.name for f in fields(Reading)}


def _pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError('duplicate JSON field')
        result[k] = v
    return result


def encode(frame):
    data = json.dumps(frame, ensure_ascii=True, allow_nan=False,
                      separators=(',', ':')).encode('ascii')
    if not 0 < len(data) <= MAX_FRAME:
        raise ValueError('telemetry frame length')
    return data


def decode(data):
    if not 0 < len(data) <= MAX_FRAME:
        raise ValueError('telemetry frame length')
    value = json.loads(data.decode('utf-8'), object_pairs_hook=_pairs)
    if not isinstance(value, dict):
        raise ValueError('telemetry object required')
    return value


def identity(session, generation, request):
    return dict(v=VERSION, session=session, generation=generation, request=request)


def check(frame, expected, extra):
    if set(frame) != set(expected) | set(extra):
        raise ValueError('telemetry frame schema')
    for k, v in expected.items():
        if type(frame[k]) is not type(v) or frame[k] != v:
            raise ValueError('telemetry frame identity')


def integer(value, optional=False):
    if optional and value is None:
        return
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError('invalid telemetry integer')


def number(value, maximum=None):
    if value is None:
        return
    if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
            or (maximum is not None and value > maximum)):
        raise ValueError('invalid telemetry number')


def sample_frame(snapshot, ident, begin, end):
    evidence = snapshot.evidence
    if evidence is None:
        raise ValueError('missing source evidence')
    return dict(ident, kind='sample', begin=begin, end=end,
                required=list(evidence.required), peak=evidence.gpu_batch_peak,
                readings={k: asdict(v) for k, v in evidence.readings.items()})


class EpochMap:
    """Map each field's (generation, local epoch), without refreshing TTL."""
    def __init__(self):
        self.last = {}

    def rebuild(self, frame, ident, required, now, submitted):
        check(frame, dict(ident, kind='sample'),
              ('begin', 'end', 'required', 'peak', 'readings'))
        begin, end = frame['begin'], frame['end']
        integer(begin)
        integer(end)
        if not submitted <= begin <= end <= now or frame['required'] != list(required):
            raise ValueError('telemetry timing/configuration mismatch')
        if not isinstance(frame['readings'], dict) or set(frame['readings']) != set(required):
            raise ValueError('telemetry fields mismatch')
        number(frame['peak'], 100)
        readings = {}
        updated = dict(self.last)
        for name, raw in frame['readings'].items():
            if not isinstance(raw, dict) or set(raw) != READING_KEYS:
                raise ValueError('reading schema')
            for key in ('query_start_ns', 'query_end_ns', 'source_epoch'):
                integer(raw[key])
            for key in ('sample_id', 'expires_at_ns', 'observed_at_ns'):
                integer(raw[key], optional=True)
            for key in ('detail', 'source', 'sample_id_domain'):
                if type(raw[key]) is not str or len(raw[key]) > 512:
                    raise ValueError('reading text')
            number(raw['value'], 100 if name.endswith('_pct') else None)
            if not raw['query_start_ns'] <= raw['query_end_ns'] <= end:
                raise ValueError('reading time')
            r = Reading(**dict(raw, quality=Quality(raw['quality'])))
            if r.observed_at_ns is not None and r.observed_at_ns > r.query_end_ns:
                raise ValueError('observation occurs after query return')
            if r.source == 'nvidia-smi' and r.quality == Quality.FRESH:
                raise ValueError('diagnostic is not fresh evidence')
            if r.quality == Quality.FRESH:
                if r.sample_id is None or r.expires_at_ns is None:
                    raise ValueError('fresh reading without identity')
                # Do not refresh or extend source TTL at IPC receipt.
                maximum_expiry = (r.query_end_ns + GPU_TTL_NS if name == 'gpu_pct'
                                  else r.query_start_ns + HOST_TTL_NS)
                if r.source == CUPTI_SOURCE:
                    if name != 'gpu_pct' or r.sample_id_domain != 'cupti_capture_epoch':
                        raise ValueError('invalid CUPTI field or identity domain')
                    maximum_expiry = min(maximum_expiry, r.query_start_ns + GPU_TTL_NS)
                if r.observed_at_ns is not None:
                    # When the source exposes actual observation time, an
                    # older observation must not inherit a later query's TTL.
                    ttl = GPU_TTL_NS if name == 'gpu_pct' else HOST_TTL_NS
                    maximum_expiry = min(maximum_expiry, r.observed_at_ns + ttl)
                if r.expires_at_ns > maximum_expiry:
                    raise ValueError('source TTL exceeds original policy')
            local = (ident['generation'], r.source_epoch)
            prev = updated.get(name)
            mapped = 0
            if prev:
                old_local, old_mapped, old_id, old_reading = prev
                if local < old_local:
                    raise ValueError('source epoch regressed')
                mapped = old_mapped + int(local != old_local)
                if local == old_local and old_id is not None and r.sample_id is not None:
                    if r.sample_id < old_id or (r.sample_id == old_id and r != old_reading):
                        raise ValueError('source sample regressed/conflicted')
            # Keep last identified source sample even across unidentified readings.
            if prev and local == prev[0] and r.sample_id is None:
                updated[name] = prev
            else:
                updated[name] = (local, mapped, r.sample_id, r)
            readings[name] = replace(r, source_epoch=mapped)
        self.last = updated
        return Snapshot(*(readings[k].value if k in readings else None
                          for k in (*HOST_FIELDS, *GPU_FIELDS)),
                        evidence=Evidence(MappingProxyType(readings), required, frame['peak']))
