"""Exact quantities and validation shared by the three domains."""
import json
import re
from fractions import Fraction


class Rejected(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise Rejected(code)


def quantity(value):
    if isinstance(value, Fraction):
        return value
    require(type(value) is int or (isinstance(value, str) and re.fullmatch(
        r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+|[0-9]+/[0-9]+)', value)),
        'invalid_quantity')
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise Rejected('invalid_quantity') from exc


def exact(value):
    if isinstance(value, Fraction):
        return f'{value.numerator}/{value.denominator}'
    if isinstance(value, dict):
        return {k: exact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [exact(v) for v in value]
    return value


def dump(value):
    return json.dumps(exact(value), ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def natural(value):
    require(type(value) is int and value >= 0, 'invalid_coordinate_or_version')
    return value


def structure(value):
    require(isinstance(value, (list, dict)), 'invalid_parameters')
    return value


def identity(value):
    require(isinstance(value, str) and bool(value.strip()), 'invalid_identity')
    return value
