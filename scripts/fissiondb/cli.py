"""Product maintenance commands; each operation reports failures explicitly."""
import argparse
import json
import time


def main():
    parser=argparse.ArgumentParser(prog='fissiondb-build')
    sub=parser.add_subparsers(dest='command',required=True)
    create=sub.add_parser('create',help='Create an empty vector-only or mapped collection')
    create.add_argument('--index',required=True)
    kind=create.add_mutually_exclusive_group(required=True)
    kind.add_argument('--dim',type=int,help='Legacy vector-only adaptive collection')
    kind.add_argument('--mapping',help='JSON mapping for a typed cascade collection')
    create.add_argument('--cell-capacity',type=int,default=None,
                        help='Split threshold: automatic max(64, 2*input dimension) by default or with 0; override with 64..65536')
    create.add_argument('--max-cells',type=int,default=300_000)
    create.add_argument('--ordered-fields',help='Exact timestamp/int64/float64 schema JSON for an adaptive --dim collection')
    convert=sub.add_parser('convert',help='Resumable residual conversion for dimensions 1..1024')
    convert.add_argument('--index',required=True)
    convert.add_argument('--base',required=True)
    convert.add_argument('--output',required=True)
    for name, help_text in [('snapshot','Offline complete mapped-collection backup'),
                            ('restore','Restore a verified mapped-collection snapshot')]:
        action=sub.add_parser(name,help=help_text)
        action.add_argument('--source',required=True)
        action.add_argument('--output',required=True)
    prepare=sub.add_parser('prepare',help='Resume interrupted mapped base preparation')
    prepare.add_argument('--index',required=True)
    compact=sub.add_parser('compact',help='Offline consolidation into a new mapped collection; preserves IDs')
    compact.add_argument('--source',required=True)
    compact.add_argument('--output',required=True)
    compact.add_argument('--threads',type=int,default=1)
    compact.add_argument('--anchors',type=int)
    ingest=sub.add_parser('import',help='Stream JSONL id/vector/document/operation_id into a mapped collection')
    ingest.add_argument('--index',required=True)
    ingest.add_argument('--input',required=True)
    args=parser.parse_args()
    ordered=None
    if args.command=='create' and args.ordered_fields is not None:
        if args.mapping:
            parser.error('--ordered-fields applies only to --dim; mapped collections declare fields in --mapping')
        try:
            from ._ordered_meta import schema
            ordered=schema(json.loads(args.ordered_fields))
        except (ValueError,TypeError) as exc:
            parser.error(str(exc))
    if args.command=='compact':
        from .collection_compact import compact
        output=compact(args.source,args.output,threads=args.threads,anchors=args.anchors)
        print(json.dumps({'output':str(output)}))
        return
    if args.command in ('snapshot','restore'):
        from .collection_backup import create as snapshot, restore
        action=snapshot if args.command=='snapshot' else restore
        print(json.dumps({'output':str(action(args.source,args.output))}))
        return
    if args.command in ('prepare','import'):
        from .collection import Collection
        with Collection(args.index,start_worker=False) as collection:
            if args.command=='prepare':
                print(json.dumps({'prepared':collection.prepare()}));return
            accepted=0
            try:
                with open(args.input,encoding='utf8') as source:
                    for line in source:
                        row=json.loads(line)
                        collection.upsert(row['id'],row['vector'],row['document'],
                            operation_id=row['operation_id'],expected_revision=row.get('expected_revision'))
                        accepted+=1
                        if accepted%256==0:collection.publish()
                while collection.live.stats()['pending']:collection.publish()
            except Exception:
                print(json.dumps({'accepted_in_this_run':accepted,'state':collection.live.stats()}))
                raise
            print(json.dumps({'accepted_in_this_run':accepted,'state':collection.live.stats()}))
        return
    from .anchors import AnchorIndex
    started=time.perf_counter()
    if args.command=='create' and args.mapping:
        from .collection import Collection
        with open(args.mapping,encoding='utf8') as source: mapping=json.load(source)
        with Collection.create(args.index,mapping) as collection:
            print(json.dumps({'directory':str(collection.directory),**collection.stats()}))
        return
    if args.command=='create':
        with AnchorIndex.create(args.index,args.dim,cell_capacity=args.cell_capacity,max_cells=args.max_cells,
                                ordered_fields=ordered) as index:
            print(json.dumps({'directory':str(index.directory),'dim':index.dim,'count':index.count,
                              'cell_capacity':index.fission_capacity,'fission':index.fission_stats,
                              'ordered_fields':dict(index.ordered_fields)}))
        return
    with AnchorIndex(args.index,args.base) as index:
        output=index.build_residual(args.output)
    print(json.dumps({'output':str(output),'seconds':time.perf_counter()-started,
                      'bytes':(output/'res512.bin').stat().st_size}))


if __name__=='__main__':
    main()
