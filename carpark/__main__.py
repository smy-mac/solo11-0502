"""Offline JSON command interface."""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import audit, bay, dispatch, fixtures, machine, pallet
from .store import Store, encode


def parser():
    cli=argparse.ArgumentParser(description='离线训练车库账务')
    cli.add_argument('--db',required=True,help='SQLite 账文件')
    groups=cli.add_subparsers(dest='group',required=True)
    for name in ('init','demo'):
        groups.add_parser(name)
    for name,actions in (('pallet',pallet.ACTIONS|dispatch.ACTIONS),('bay',bay.ACTIONS),('machine',machine.ACTIONS)):
        group=groups.add_parser(name)
        sub=group.add_subparsers(dest='action',required=True)
        sub.add_parser('show').add_argument('--at',type=int)
        for action in sorted(actions):
            sub.add_parser(action).add_argument('request',type=Path,help='JSON 请求文件')
        sub.add_parser('import-fixture').add_argument('name',choices=('normal','failure'))
    history=groups.add_parser('audit')
    history.add_argument('--at',type=int)
    history.add_argument('--history',action='store_true')
    return cli


def main(argv=None):
    args=parser().parse_args(argv)
    try:
        store=Store(args.db)
        with closing(store.db):
            if args.group=='init':
                store.init()
                result={'status':'accepted','schema':1}
            elif args.group=='demo':
                store.init()
                result=fixtures.demo(store)
            elif args.group=='audit':
                result=(audit.history if args.history else audit.reconcile)(store,args.at)
            elif args.action=='show':
                result=audit.show(store,args.group,args.at)
            elif args.action=='import-fixture':
                result=fixtures.independent(store,args.group,args.name)
            else:
                result=store.execute(args.group,args.action,json.loads(args.request.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        result={'status':'input_error','reason':'REQUEST_FILE'}
    except sqlite3.Error as exc:
        result={'status':'retry','reason':'LOCK_BUSY'} if exc.sqlite_errorcode in (5,6) else {'status':'error','reason':'STORAGE_ERROR'}
    except AssertionError as exc:
        result={'status':'error','reason':'FIXTURE_CONFLICT','detail':exc.args[0]}
    print(encode(result))
    return {'rejected':2,'input_error':3,'retry':4,'error':5}.get(result.get('status'),0 if result.get('ok',True) else 5)


if __name__=='__main__':
    sys.exit(main())
