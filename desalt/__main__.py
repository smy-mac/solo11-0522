import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import demo
from .audit import audit, show
from .ledger import ACTIONS, connect, execute, initialize
from .model import dump


class Parser(argparse.ArgumentParser):
    def error(self, message):
        print(dump({'code': 'invalid_arguments', 'message': message}))
        raise SystemExit(2)


def parser():
    root = Parser(description='离线训练实绩簿')
    root.add_argument('--db', help='SQLite 文件路径')
    commands = root.add_subparsers(dest='command', required=True)

    def command(parent, name):
        child = parent.add_parser(name)
        child.add_argument('--db', default=argparse.SUPPRESS)
        return child

    command(commands, 'init')
    command(commands, 'plan').add_argument('--input', required=True, type=Path)
    for domain in ('lot', 'membrane', 'exchanger', 'crystal'):
        group = command(commands, domain).add_subparsers(dest='operation', required=True)
        for action in ACTIONS:
            if action.startswith(domain+'.'):
                command(group, action.split('.')[1]).add_argument('--input', required=True, type=Path)
    acceptance = command(commands, 'acceptance').add_subparsers(dest='operation', required=True)
    for action in ACTIONS:
        if action.startswith('acceptance.'):
            command(acceptance, action.split('.', 1)[1]).add_argument('--input', required=True, type=Path)
    command(commands, 'audit').add_argument('--case', required=True)
    query = command(commands, 'show')
    query.add_argument('--case', required=True)
    query.add_argument('--id', required=True)
    command(commands, 'demo').add_argument('--case', required=True, choices=['all', *demo.names()])
    return root


def dispatch(args, db):
    if args.command == 'init':
        return 0, initialize(db)
    if args.command == 'demo':
        initialize(db)
        names = demo.names() if args.case == 'all' else [args.case]
        return 0, {'code': 'ok', 'cases': [demo.run_case(db, name) for name in names]}
    if args.command in ('audit', 'show'):
        data = audit(db, args.case) if args.command == 'audit' else show(db, args.case, args.id)
        return (0 if data['code'] == 'ok' else 2), data
    try:
        payload = json.loads(args.input.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return 2, {'code': 'invalid_input_file'}
    operation = getattr(args, 'operation', None)
    action = args.command + '.' + operation if operation else args.command
    return execute(db, action, payload)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'demo' and not args.db:
            with TemporaryDirectory(prefix='desalt-') as tmp, closing(connect(Path(tmp)/'demo.sqlite')) as db:
                status, body = dispatch(args, db)
        elif not args.db:
            status, body = 2, {'code': 'db_required'}
        else:
            with closing(connect(args.db)) as db:
                status, body = dispatch(args, db)
    except (sqlite3.Error, OSError):
        status, body = 3, {'code': 'storage_failure'}
    except AssertionError as exc:
        status, body = 2, {'code': 'fixture_mismatch', 'message': str(exc)}
    print(dump(body))
    return status


if __name__ == '__main__':
    sys.exit(main())
