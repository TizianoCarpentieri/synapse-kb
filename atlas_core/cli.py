from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from .common import ACCOUNTED_STATES, AtlasError, DEFAULT_PROFILE, PROFILES, SNAPSHOT_FOLDERS, VERSION
from .workspace import doctor, init_workspace, load_workspace, operation_lock, write_launcher

_NOTE_KINDS = ('correzione_agente', 'eccezione_deroga', 'prerequisito_vincolo',
               'biforcazione_caso', 'ambito_applicazione', 'sostituzione_versione',
               'appunto_condiviso', 'precedente')
_FLAG_REASONS = ('no_answer', 'missing_info', 'wrong_terminology', 'ambiguous_scope',
                 'outdated_source', 'possible_error', 'wrong_answer', 'escalated', 'other')

def parser():
    p = argparse.ArgumentParser(description='Synapse KB: local document evidence and agent onboarding (alpha).')
    p.add_argument('--version', action='version', version='Synapse KB ' + VERSION)
    sub = p.add_subparsers(dest='command', required=True)
    c = sub.add_parser('init', aliases=['inizia'], help='Guided workspace setup; external sources stay in place.')
    c.add_argument('--workspace', type=Path, default=Path('workspaces/main'))
    c.add_argument('--source', type=Path)
    c.add_argument('--demo', action='store_true')
    c.add_argument('--empty', action='store_true', help='Create an empty documents folder without interactive prompts.')
    c.add_argument('--rules-file', type=Path)
    c.add_argument('--profile', choices=PROFILES, default=DEFAULT_PROFILE)
    c.add_argument('--exclude', action='append', default=[])
    c.add_argument('--no-build', action='store_true')
    c = sub.add_parser('doctor', help='Check the runtime; with --workspace, show setup progress and the next step.')
    c.add_argument('--workspace', type=Path)
    c.add_argument('--source', type=Path, help='Pre-check a source folder for PDFs before init (reports if pypdf install is needed).')
    aliases = {'prepara': ['build'], 'aggiorna': ['update'], 'esplora': ['explore'],
               'cerca': ['search'], 'leggi': ['read'], 'stato': ['status'],
               'esporta': ['export'], 'annota': ['annotate'], 'collega': ['link'],
               'dipendenze': ['dependencies'], 'appunti': ['notes'], 'grafo': ['graph'],
               'eventi': ['events'], 'servi': ['serve'], 'consulta': ['consult'], 'guida': ['guide'],
               'panorama': ['overview'], 'studia': ['study'], 'sintesi': ['insight'], 'precedente': ['precedent'],
               'tabella': ['table'], 'ruolo': ['role'], 'ponte': ['bridge'],
               'segnala': ['flag'], 'calibra': ['calibrate'], 'collauda': ['eval']}
    for name, names in aliases.items():
        c = sub.add_parser(name, aliases=names)
        c.set_defaults(command=name)
        c.add_argument('--workspace', type=Path, help='Configured workspace; defaults to the current directory.')
        c.add_argument('--indice', '--index', type=Path)
        c.add_argument('--role', '--ruolo', dest='role', metavar='NAME',
                       help='Consultation role from WORKSPACE/roles/NAME.toml (enforces visibility and permission).')
        c.add_argument('--session', dest='session_id', metavar='ID',
                       help='Optional session ID for redacted usage/review grouping (falls back to SYNAPSE_SESSION or 15-min window).')
        c.add_argument('--model', '--modello', dest='model', default=None, metavar='NAME',
                       help='Optional model identifier for redacted telemetry (falls back to SYNAPSE_MODEL).')
        c.add_argument('--json', action='store_true')
        if name in ('prepara', 'aggiorna'):
            if name == 'prepara':
                c.add_argument('cartella', type=Path)
                c.add_argument('--output', type=Path)
            c.add_argument('--profilo', '--profile', choices=PROFILES)
            c.add_argument('--parole', type=int)
            c.add_argument('--rami', type=int)
            c.add_argument('--escludi', action='append', default=[])
            c.add_argument('--verifica', action='store_true')
            c.add_argument('--ricostruisci', action='store_true')
            c.add_argument('--max-mib', type=int, default=2048)
            c.add_argument('--quiet', action='store_true')
        elif name in ('esplora', 'cerca', 'leggi', 'consulta'):
            c.add_argument('--max-chars', type=int, default={'leggi': 12000, 'consulta': 9000}.get(name))
            c.add_argument('--no-graph', action='store_true', help='Disable related evidence for controlled A/B tests.')
            c.add_argument('--no-guide', action='store_true', help='Omit the workspace guidance for this branch.')
            c.add_argument('--related-limit', type=int, default=8 if name == 'consulta' else 6)
            if name == 'consulta':
                c.add_argument('richiesta', help='Words of the question; one call searches, reads and adds related evidence.')
                c.add_argument('--ambito', '--scope', default='root')
                c.add_argument('--limit', type=int, default=3, help='Source texts to read in full (1–8).')
                continue
            if name == 'esplora':
                c.add_argument('riferimento', nargs='?', default='root')
                c.add_argument('--richiesta')
                c.add_argument('--offset', type=int, default=0,
                               help='Zero-based entry offset for map pagination (copy from continua_offset).')
            elif name == 'cerca':
                c.add_argument('richiesta')
                c.add_argument('--ambito', '--scope', default='root')
                c.add_argument('--limit', type=int, default=6)
                c.add_argument('--tutti', '--all', action='store_true')
                c.add_argument('--offset', type=int, default=0,
                               help='Zero-based result offset for --all/--tutti pagination (copy from continua_offset).')
                c.add_argument('--edizione')
            else:
                c.add_argument('riferimenti', nargs='+')
                c.add_argument('--offset', type=int, default=0,
                               help='UTF-8 byte offset within the reference (copy from continua_offset; NOT a line number — for lines use path:LINE).')
                c.add_argument('--verifica', action='store_true')
                c.add_argument('--vicini', '--neighbors', type=int, default=0)
                c.add_argument('--sezione', '--section', action='store_true',
                               help='Read the whole section that contains the passage.')
        elif name == 'esporta':
            c.add_argument('--limit', type=int, default=200)
            c.add_argument('--output', type=Path, help='Export role-filtered HTML/JSON/Obsidian bundle to DIR.')
        elif name in ('annota', 'collega'):
            if name == 'annota':
                c.add_argument('testo')
                c.add_argument('--titolo', '--title', default='Observation')
                c.add_argument('--collega', nargs='+', default=[])
                c.add_argument('--verso', nargs='+', default=[])
            else:
                c.add_argument('origine')
                c.add_argument('destinazione')
                c.add_argument('--nota', '--note', required=True)
                c.add_argument('--ancora', default='Explicit link')
            c.add_argument('--author', default='agent')
            c.add_argument('--status', choices=('proposed', 'confirmed'), default='proposed')
            c.add_argument('--tipo', choices=_NOTE_KINDS, default='correzione_agente')
            c.add_argument('--expires', help='Expiration date YYYY-MM-DD, interpreted in UTC.')
        elif name == 'dipendenze':
            c.add_argument('riferimenti', nargs='+')
            c.add_argument('--limit', type=int, default=50)
        elif name == 'appunti':
            c.add_argument('id', nargs='?', type=int)
            c.add_argument('--revoke', type=int)
            c.add_argument('--review', action='store_true', help='Bindings that are not verified by identical text.')
            c.add_argument('--rebind', type=int, metavar='ID', help='A person accepts the proposed new passages of a note.')
            c.add_argument('--import', dest='import_file', type=Path, metavar='MEMORY_JSON',
                           help='Merge notes exported by another workspace.')
            c.add_argument('--keep-status', action='store_true', help='With --import: keep "confirmed" labels.')
            c.add_argument('--author', default='agent')
        elif name == 'eventi':
            c.add_argument('--since', type=int, default=0)
            c.add_argument('--limit', type=int, default=200)
            c.add_argument('--days', '--giorni', dest='days', type=int, default=None,
                           help='Filter events to the last N days (read filter only; hash chain untouched).')
            c.add_argument('--kind', '--tipo', dest='kind', default=None,
                           help='Filter events by exact event kind.')
            c.add_argument('--verify', '--verifica', action='store_true', help='Recompute the hash chain.')
        elif name == 'grafo':
            c.add_argument('--rebuild', action='store_true')
            c.add_argument('--verifica', '--verify', action='store_true',
                           help='With --rebuild: re-hash every source file on disk instead of trusting stat metadata.')
            c.add_argument('--output', type=Path, help='Export role-filtered visuals snapshot to DIR.')
        elif name == 'servi':
            c.add_argument('--toolset', choices=('minimal', 'consult', 'full'), default='full',
                           help='MCP tool profile (always intersected with active --role permissions; default: full).')
        elif name == 'panorama':
            c.add_argument('voci', nargs='*', metavar='FACET [KEY [VALUE]]',
                           help='Nothing: the map of the whole collection. A facet (fields/campi, links/collegamenti, '
                                'dates/date, names/nomi, relations/relazioni, sources/fonti) or a reading lens: its counts. '
                                'Then KEY or KEY=VALUE: the rows behind one count.')
            c.add_argument('--ambito', '--scope', default='root', help='Folder, document or section to count on.')
            c.add_argument('--limit', type=int, default=50)
            c.add_argument('--offset', type=int, default=0)
            c.add_argument('--max-chars', type=int, default=6000)
            c.add_argument('--completo', '--full', action='store_true', help='Include full coverage path lists and expanded summary previews.')
            c.add_argument('--no-guide', action='store_true', help='Omit the workspace guidance for this branch.')
            c.add_argument('--orfani', '--orphans', action='store_true', help='links: documents no other document links to.')
            c.add_argument('--rotti', '--broken', action='store_true', help='links: links that name no file, or more than one.')
            c.add_argument('--verso', '--to', metavar='PATH', help='links: who links to this document.')
            c.add_argument('--da', '--from', metavar='PATH', help='links: what this document links to.')
            c.add_argument('--metadati', '--metadata', action='store_true', help='dates: those stated in front matter instead of the text.')
            c.add_argument('--tutti', '--all', action='store_true', help='names: include words capitalised only at the start of a sentence.')
            c.add_argument('--per', '--by', metavar='ATTRIBUTE', help='A reading lens: count subjects by one attribute.')
            c.add_argument('--tempo', '--timeline', action='store_true', help='A reading lens: first and last time of each subject.')
        elif name == 'studia':
            c.add_argument('lente', nargs='?', metavar='LENS',
                           help='Nothing: the lenses and how much each has read. A lens: the next passages to read under it.')
            c.add_argument('--define', type=Path, metavar='FILE', help='Create or replace the lens from a JSON definition.')
            c.add_argument('--define-json', metavar='JSON', help=argparse.SUPPRESS)
            c.add_argument('--show', action='store_true', help='The definition of the lens and its coverage.')
            c.add_argument('--record', type=Path, metavar='FILE',
                           help='Save a reading: {"read": [REFERENCES], "facts": [...]}. A quote that is not in its passage saves nothing.')
            c.add_argument('--record-json', metavar='JSON', help=argparse.SUPPRESS)
            c.add_argument('--revoke', type=int, nargs='+', metavar='FACT', help='Withdraw facts.')
            c.add_argument('--confirm', type=int, nargs='+', metavar='FACT', help='A named person confirms facts (--author).')
            c.add_argument('--alias', metavar='"OTHER NAME=SUBJECT"', help='Count facts about OTHER NAME with SUBJECT (needs --kind).')
            c.add_argument('--kind', metavar='KIND')
            c.add_argument('--ambito', '--scope', default='root')
            c.add_argument('--max-chars', type=int, default=12000, help='Size of a reading batch.')
            c.add_argument('--author', default='agent')
        elif name == 'precedente':
            c.add_argument('id', type=int, nargs='?')
            mode = c.add_mutually_exclusive_group(required=True)
            mode.add_argument('--record', type=Path, help='Record the words of a person and the conditions of a case.')
            mode.add_argument('--case', '--caso', type=Path, help='Compare a new case with this precedent.')
            mode.add_argument('--case-json', metavar='JSON', help=argparse.SUPPRESS)
            c.add_argument('--collega', '--sources', nargs='+', default=[])
            c.add_argument('--author', default='agent')
            c.add_argument('--confirm-reuse', '--conferma-riuso', metavar='NAME')
        elif name == 'sintesi':
            c.add_argument('id', nargs='?', type=int, help='Nothing: every insight. A number: that one.')
            c.add_argument('--add', type=Path, metavar='FILE',
                           help='{"lens", "title", "statement", "supports": [FACTS], "contradicts": [FACTS], "counter_search"}')
            c.add_argument('--add-json', metavar='JSON', help=argparse.SUPPRESS)
            c.add_argument('--react', metavar='TEXT', help='The answer of the person the insight concerns, in their words.')
            c.add_argument('--verdict', choices=('agree', 'partly', 'disagree'))
            c.add_argument('--revoke', type=int, metavar='ID')
            c.add_argument('--lens', metavar='LENS')
            c.add_argument('--max-chars', type=int, default=20000)
            c.add_argument('--author', default='agent')
        elif name == 'guida':
            c.add_argument('ambito', nargs='?', default=None, help='Folder or document path in the collection; root by default.')
            c.add_argument('--set', dest='set_text', metavar='TEXT', help='Replace the guide of this scope.')
            c.add_argument('--set-file', type=Path, metavar='FILE', help='Replace the guide with the content of a text file.')
            c.add_argument('--remove', action='store_true')
            c.add_argument('--list', dest='list_all', action='store_true')
            c.add_argument('--alert', '--avviso', dest='alert', metavar='TEXT',
                           help='Append an expiring UTC operational alert (requires --expires ISO_UTC and human --author).')
            c.add_argument('--expires', '--scadenza', dest='expires', metavar='ISO_UTC',
                           help='UTC expiration timestamp for --alert (e.g. 2026-12-31T23:59:59Z or YYYY-MM-DD).')
            c.add_argument('--for-role', '--per-ruolo', dest='for_role', metavar='NAME',
                           help='Write/clear expiring operational alerts inside WORKSPACE/roles/NAME.md (Constraint R5).')
            c.add_argument('--clear-expired', '--pulisci-scaduti', dest='clear_expired', action='store_true',
                           help='Remove expired operational alert blocks from guides and/or roles/<name>.md.')
            c.add_argument('--author', default='owner')
        elif name == 'tabella':
            c.add_argument('azione', nargs='?', default='list',
                           choices=('list', 'elenco', 'schema', 'query', 'cerca', 'count', 'conta'),
                           help='list/elenco, schema, query/cerca, or count/conta.')
            c.add_argument('nome', nargs='?', help='Table name (for schema, query, count).')
            c.add_argument('testo', nargs='?', help='Optional full-text query terms.')
            c.add_argument('--where', action='append', default=[], metavar='COL=VAL')
            c.add_argument('--exact', action='store_true', help='Case-sensitive exact --where equality.')
            c.add_argument('--min', dest='min_vals', action='append', default=[], metavar='COL=NUM')
            c.add_argument('--max', dest='max_vals', action='append', default=[], metavar='COL=NUM')
            c.add_argument('--join', dest='joins', action='append', default=[], metavar='TABLE[:L=R]')
            c.add_argument('--group-by', dest='group_by', metavar='COL')
            c.add_argument('--by', '--per', dest='by', metavar='COL')
            c.add_argument('--stats', metavar='NUM_COL')
            c.add_argument('--sort', metavar='relevance|COL:asc|COL:desc')
            c.add_argument('--ambito', '--scope', default='', help='list: restrict to a folder or source path.')
            c.add_argument('--completo', '--full', action='store_true',
                           help='list: include all candidate joins instead of capping to top 12.')
            c.add_argument('--no-guide', action='store_true', help='Omit the workspace guidance for this branch.')
            c.add_argument('--limit', type=int)
            c.add_argument('--offset', type=int, default=0)
            c.add_argument('--max-chars', type=int, default=None)
        elif name == 'ruolo':
            c.add_argument('azione', nargs='?', default='list',
                           choices=('list', 'elenco', 'init', 'crea', 'preview', 'anteprima'),
                           help='list/elenco, init/crea, or preview/anteprima.')
            c.add_argument('nome', nargs='?', help='Role name.')
            c.add_argument('--preset', choices=('external', 'team', 'admin'), default='external')
            c.add_argument('--permission', choices=('readonly', 'admin'))
            c.add_argument('--description')
            c.add_argument('--include', action='append', default=[])
            c.add_argument('--exclude', action='append', default=[])
            c.add_argument('--exclude-table', dest='exclude_tables', action='append', default=[])
            c.add_argument('--allow-guide', dest='allow_guides', action='append', default=[])
            c.add_argument('--voice', default='')
            c.add_argument('--rules-file', type=Path)
            c.add_argument('--author', default='owner')
            c.add_argument('--force', action='store_true')
        elif name == 'ponte':
            c.add_argument('id', nargs='?', type=int, help='Optional bridge ID to inspect.')
            c.add_argument('--add', action='store_true', help='Add a new lexical/semantic bridge.')
            c.add_argument('--phrases', '--frasi', metavar='P1|P2', help='Pipe-separated whole expressions.')
            c.add_argument('--kind', '--tipo', choices=('terms', 'path', 'section', 'table_filter'))
            c.add_argument('--target', '--destinazione', metavar='SPEC', help='Target terms, path, path#Heading, or TABLE:COL=VAL.')
            c.add_argument('--for-role', '--per-ruolo', dest='for_role', default='*', metavar='ROLE|*',
                           help='Role scope of this bridge ("*" for all roles, or a specific role name).')
            c.add_argument('--rationale', '--motivo', default='')
            c.add_argument('--status', choices=('proposed', 'confirmed'), default='proposed')
            c.add_argument('--filter-status', dest='filter_status', choices=('proposed', 'confirmed', 'review', 'revoked'))
            c.add_argument('--confirm', type=int, metavar='ID', help='Human-confirm a proposed or review bridge.')
            c.add_argument('--revoke', type=int, metavar='ID', help='Monotonely revoke a bridge.')
            c.add_argument('--review', action='store_true', help='List bridges needing structural review.')
            c.add_argument('--lint', '--verifica-ponti', dest='lint', action='store_true',
                           help='Audit bridges for high-df single-word triggers (>5%%), per-role collisions, and target dry-run hits.')
            c.add_argument('--match', metavar='QUERY', help='Dry-run which confirmed bridges match QUERY.')
            c.add_argument('--import', dest='import_file', type=Path, metavar='BRIDGES_JSON',
                           help='Merge bridges exported in _atlas/bridges.json.')
            c.add_argument('--keep-status', action='store_true', help='With --import: keep confirmed statuses (requires human --author).')
            c.add_argument('--author', default='agent')
        elif name == 'segnala':
            c.add_argument('topic', help='Short plain-text description of the consultation gap or issue.')
            c.add_argument('--reason', '--motivo', choices=_FLAG_REASONS, default='other')
            c.add_argument('--note', '--nota', default='')
            c.add_argument('--query', '--richiesta', default='')
            c.add_argument('--ref', dest='cited_refs', action='append', default=[])
            c.add_argument('--source', dest='flag_source', default='manual_flag', help=argparse.SUPPRESS)
        elif name == 'calibra':
            c.add_argument('azione', nargs='?', default='inspect',
                           choices=('inspect', 'ispeziona', 'approve', 'approva', 'reject', 'rifiuta',
                                    'apply', 'applica', 'queue', 'coda', 'stats', 'statistiche'),
                           help='inspect/ispeziona, approve/approva, reject/rifiuta, apply/applica, queue/coda, or stats/statistiche.')
            c.add_argument('voci', nargs='*', metavar='ID_OR_FILE',
                           help='Proposal IDs (for approve/reject) or batch JSON file path (for apply).')
            c.add_argument('--since-update', '--dopo-aggiornamento', dest='since_update', action='store_true',
                           help='Scope inspect exclusively to sources/branches affected by the latest update.')
            c.add_argument('--seed-glossary', '--glossario', dest='seed_glossary', action='store_true',
                           help='With inspect: extract explicit acronym definitions as proposed bridge candidates.')
            c.add_argument('--save-eval', '--salva-collaudo', dest='save_eval', action='store_true',
                           help='With approve: append revision-stable regression cases to WORKSPACE/evals.jsonl.')
            c.add_argument('--days', '--giorni', dest='days', type=int, default=30,
                           help='With stats: lookback window in days (default: 30).')
            c.add_argument('--by', '--per', dest='by', choices=('role', 'model', 'command'), default=None,
                           help='With stats: break down metrics by role, model, or command.')
            c.add_argument('--author', default='agent')
            c.add_argument('--keep-queue', dest='keep_queue', action='store_true',
                           help='With reject: keep linked review_queue entries open.')
        elif name == 'collauda':
            c.add_argument('--file', '--file-eval', dest='eval_file', type=Path, default=None,
                           help='Path to evals.jsonl (default: WORKSPACE/evals.jsonl).')
            c.add_argument('--fail-fast', dest='fail_fast', action='store_true',
                           help='Stop immediately after the first failed eval case.')
    return p


def update(source, index, profile=DEFAULT_PROFILE, snapshot_folders=None, **kwargs):
    from .common import json_text, snapshot_names
    from .graph import build_dependencies, graph_policy
    from .index import build, connect, meta, set_meta, sync_snapshot_flags
    from . import bridges, memory, readings
    from .visuals import export_graph
    folders = snapshot_names(snapshot_folders) if snapshot_folders is not None else None
    result = build(source, output=index, profile=profile, **kwargs)
    if folders is not None:
        with connect(index, write=True) as db:
            changed_folders = meta(db, 'snapshot_folders') != json_text(list(folders))
            if changed_folders or meta(db, 'has_snapshots') is None:
                db.execute('BEGIN IMMEDIATE')
                if changed_folders:
                    set_meta(db, 'snapshot_folders', json_text(list(folders)))
                sync_snapshot_flags(db, index, folders)
                db.commit()
    skip_graph = False
    if not result.get('prose_changed', True) and not kwargs.get('force'):
        with connect(index, write=True) as db:
            if (memory.exists(db) and meta(db, 'graph_edition') is not None
                    and meta(db, 'graph_policy_version') == graph_policy(db)):
                db.execute('BEGIN IMMEDIATE')
                memory.sync_memory(db, index)
                set_meta(db, 'graph_edition', meta(db, 'edition'))
                db.commit()
                skip_graph = True
    if skip_graph:
        result['dependencies'] = {'skipped': True, 'reason': 'only tabular sources changed'}
    else:
        result['dependencies'] = build_dependencies(index, verify=bool(kwargs.get('verify', False)))
    memory.backup(index)
    readings.backup(index)  # coverage and the state of every quote follow the sources
    result['bridges'] = bridges.reconcile_bridges(index)
    result['visuals'] = export_graph(index)
    notes = [n for n in memory.notes(index) if n['active']]
    result['notes_to_review'] = sum(bool(n['stale_bindings']) for n in notes)
    result['bindings'] = dict(Counter(b['state'] for n in notes for b in n['bindings']))
    return result


def get_index(args):
    if args.indice:
        return args.indice.resolve()
    if args.workspace:
        return load_workspace(args.workspace)[0] / '_atlas'
    return Path('_atlas').resolve()


def run(args):
    if args.command == 'doctor':
        return doctor(args.workspace, source=getattr(args, 'source', None))
    if args.command in ('init', 'inizia'):
        work = init_workspace(args.workspace, args.source, args.demo, args.rules_file, args.profile, args.exclude, args.empty)
        result = {'workspace': str(work), 'next': 'Run doctor --workspace on this folder: it names the next setup step. '
                                                    'For everyday use open the folder with a tool-capable agent and read its AGENTS.md.'}
        # A tiny portable launcher preserves the configured rules workspace and avoids shell quoting.
        launch = Path(sys.argv[0]).resolve()
        if launch.is_file() and launch.suffix in ('.py', '.pyz'):
            write_launcher(work, launch)
        if not args.no_build:
            work, source, config = load_workspace(work)
            with operation_lock(work / '_atlas'):
                result['build'] = update(source, work / '_atlas', config['profile'], excludes=config['excludes'],
                                         tabular=config.get('tabular'),
                                         prefer_text_twins=bool(config.get('prefer_text_twins', False)),
                                         include_agents_md=config.get('include_agents_md', False),
                                         snapshot_folders=config.get('snapshot_folders', SNAPSHOT_FOLDERS))
        return result
    if args.command in ('prepara', 'aggiorna'):
        if args.command == 'prepara':
            source = args.cartella.resolve()
            index = (args.output or args.indice or source / '_atlas').resolve()
            config = {}
        else:
            work, source, config = load_workspace(args.workspace or Path.cwd())
            index = args.indice.resolve() if args.indice else work / '_atlas'
        if index == source or source.is_relative_to(index):
            raise AtlasError('The index must not contain or replace the source folder.')
        if getattr(args, 'role', None):
            from . import roles
            r = roles.load_role(index, args.role)
            if r is not None and r.is_readonly:
                raise AtlasError('Operation not permitted for readonly role: ' + r.name)
        with operation_lock(index):
            return update(source, index, args.profilo or config.get('profile', DEFAULT_PROFILE),
                          words=args.parole, fanout=args.rami, excludes=config.get('excludes', []) + args.escludi,
                          verify=args.verifica, max_mib=args.max_mib, force=args.ricostruisci,
                          tabular=config.get('tabular'),
                          prefer_text_twins=bool(config.get('prefer_text_twins', False)),
                          include_agents_md=config.get('include_agents_md', False),
                          snapshot_folders=config.get('snapshot_folders', SNAPSHOT_FOLDERS))
    index = get_index(args)
    if not (index / 'atlas.sqlite').is_file():
        raise AtlasError('Index missing. Run init or update; from the repository pass --workspace workspaces/main.')
    if args.command == 'servi':
        from .mcp_server import serve
        return serve(index, args.workspace, role_name=getattr(args, 'role', None),
                     toolset=getattr(args, 'toolset', 'full'),
                     model=getattr(args, 'model', None))
    return dispatch(args, index)


def _given(a, *names):
    return any(getattr(a, name) not in (None, False) for name in names)


def mutates(a):
    return (a.command in ('prepara', 'aggiorna', 'annota', 'collega') or
            (a.command == 'grafo' and (getattr(a, 'rebuild', False) or getattr(a, 'output', None) is None)) or
            (a.command == 'esporta' and getattr(a, 'output', None) is None) or
            (a.command == 'ruolo' and getattr(a, 'azione', '') in ('init', 'crea')) or
            (a.command == 'ponte' and _given(a, 'add', 'confirm', 'revoke', 'import_file')) or
            (a.command == 'calibra' and getattr(a, 'azione', 'inspect') not in ('queue', 'coda', 'stats', 'statistiche')) or
            (a.command == 'precedente' and _given(a, 'record', 'confirm_reuse')) or
            (a.command == 'studia' and _given(a, 'define', 'define_json', 'record', 'record_json', 'revoke', 'confirm', 'alias')) or
            (a.command == 'sintesi' and _given(a, 'add', 'add_json', 'react', 'revoke')) or
            (a.command == 'guida' and (a.set_text is not None or a.set_file is not None or a.remove
                                       or getattr(a, 'alert', None) is not None or getattr(a, 'clear_expired', False))) or
            (a.command == 'appunti' and (a.revoke is not None or a.rebind is not None or a.import_file is not None)))


def _log_usage_safe(index, **kwargs):
    from . import telemetry
    try:
        telemetry.record_usage(index, **kwargs)
    except (AtlasError, OSError, sqlite3.Error, ValueError):
        pass


def _log_error_safe(index, **kwargs):
    from . import telemetry
    try:
        telemetry.record_error(index, **kwargs)
    except (AtlasError, OSError, sqlite3.Error, ValueError):
        pass


def dispatch(args, index, role=None):
    """Readers run on a database snapshot; only mutations queue behind the writer lock."""
    from . import roles
    if role is None:
        role = roles.load_role(index, getattr(args, 'role', None))
    if role is not None and role.is_readonly and mutates(args):
        raise AtlasError('Operation not permitted for readonly role: ' + role.name)
    if not mutates(args):
        return query(args, index, role=role)
    with operation_lock(index, wait=15):
        return query(args, index, role=role)


def query(a, index, role=None):
    if hasattr(a, 'related_limit') and not 0 <= a.related_limit <= 50:
        raise AtlasError('--related-limit must be between 0 and 50.')
    if a.command == 'segnala':
        from . import telemetry
        return telemetry.add_flag(
            index, reason=a.reason, topic=a.topic, note=a.note, query=a.query,
            cited_refs=a.cited_refs, role=role, session_id=getattr(a, 'session_id', None),
            source=getattr(a, 'flag_source', 'manual_flag'),
        )
    if a.command == 'ponte':
        from . import bridges
        if role is not None and role.is_readonly:
            raise AtlasError('Operation not permitted for readonly role: ' + role.name)
        mut_ops = sum((bool(a.add), a.confirm is not None, a.revoke is not None, a.import_file is not None))
        if mut_ops > 1:
            raise AtlasError('Use one of --add, --confirm, --revoke, or --import.')
        if a.add:
            if not a.phrases or not a.kind or not a.target:
                raise AtlasError('bridge --add requires --phrases "P1|P2", --kind terms|path|section|table_filter, and --target SPEC.')
            return bridges.add_bridge(
                index, a.phrases, a.kind, a.target, role_scope=a.for_role,
                rationale=a.rationale, author=a.author, status=a.status,
            )
        if a.confirm is not None:
            return bridges.confirm_bridge(index, a.confirm, a.author)
        if a.revoke is not None:
            return bridges.revoke_bridge(index, a.revoke, a.author)
        if a.import_file is not None:
            return bridges.import_bridges(index, a.import_file, a.author, a.keep_status)
        if a.match is not None:
            from . import roles as roles_mod
            m_role = roles_mod.load_role(index, a.for_role) if a.for_role and a.for_role != '*' else None
            matched = bridges.match_query(index, a.match, role=m_role)
            return matched if a.json else bridges.format_bridges(matched)
        st_filter = 'review' if a.review else a.filter_status
        r_filter = a.for_role if a.for_role and a.for_role != '*' else None
        if a.lint:
            data = bridges.lint_bridges(index, a.id, status=st_filter, role_scope=r_filter)
            return data if a.json else bridges.format_lint(data)
        items = bridges.list_bridges(index, a.id, status=st_filter, role_scope=r_filter)
        return items if a.json else bridges.format_bridges(items)
    if a.command == 'calibra':
        from . import calibrate, telemetry
        if role is not None and role.is_readonly:
            raise AtlasError('Operation not permitted for readonly role: ' + role.name)
        action = a.azione
        if action in ('queue', 'coda'):
            items = telemetry.read_review_queue(index, include_closed=False)
            return items if a.json else calibrate.format_queue(items)
        if action in ('stats', 'statistiche'):
            data = telemetry.stats(index, days=a.days, by=a.by)
            return data if a.json else calibrate.format_stats(data)
        if action in ('inspect', 'ispeziona'):
            data = calibrate.inspect(index, since_update=a.since_update, seed_glossary=a.seed_glossary)
            return data if a.json else calibrate.format_inspect(data)
        if action in ('approve', 'approva'):
            try:
                ids = [int(v) for v in a.voci]
            except ValueError as exc:
                raise AtlasError('calibrate approve expects numeric proposal IDs.') from exc
            return calibrate.approve(index, ids, a.author, save_eval=a.save_eval)
        if action in ('reject', 'rifiuta'):
            try:
                ids = [int(v) for v in a.voci]
            except ValueError as exc:
                raise AtlasError('calibrate reject expects numeric proposal IDs.') from exc
            return calibrate.reject(index, ids, a.author, dismiss_queue=not a.keep_queue)
        if action in ('apply', 'applica'):
            if len(a.voci) != 1:
                raise AtlasError('calibrate apply expects one JSON batch file path (or "-" for stdin).')
            return calibrate.apply_batch(index, _payload(a.voci[0], None), a.author)
    if a.command == 'collauda':
        from . import evals
        role_filter = role.name if role is not None else getattr(a, 'role', None)
        data = evals.run_evals(
            index,
            workspace=getattr(a, 'workspace', None),
            file_path=getattr(a, 'eval_file', None),
            role_filter=role_filter,
            fail_fast=bool(getattr(a, 'fail_fast', False)),
        )
        a._exit_code = 0 if data['passed'] else 1
        return data if a.json else evals.format_report(data)
    if a.command == 'ruolo':
        from . import roles
        action = a.azione
        if role is not None and role.is_readonly:
            raise AtlasError('Operation not permitted for readonly role: ' + role.name)
        if action in ('list', 'elenco'):
            items = roles.list_roles(index)
            return items if a.json else roles.format_roles_list(items)
        if not a.nome:
            raise AtlasError(f'role {action} requires a role name.')
        if action in ('init', 'crea'):
            rules_text = a.rules_file.read_text(encoding='utf-8-sig') if a.rules_file else None
            return roles.init_role(
                index, a.nome, preset=a.preset, permission=a.permission, description=a.description,
                include=a.include, exclude=a.exclude, exclude_tables=a.exclude_tables,
                allow_guides=a.allow_guides, voice=a.voice, rules_text=rules_text,
                author=a.author, force=a.force,
            )
        if action in ('preview', 'anteprima'):
            data = roles.preview_role(index, a.nome)
            return data if a.json else roles.format_preview(data)
    if a.command == 'tabella':
        from . import tables
        action = a.azione
        if action in ('list', 'elenco'):
            scope_arg = a.ambito
            if scope_arg and scope_arg not in ('.', 'root'):
                from .view import localize
                scope_arg = localize(index, [scope_arg])[0]
            budget = a.max_chars if a.max_chars is not None else (200000 if a.completo else 8000)
            if a.json:
                return tables.list_tables(
                    index, allowed_paths=role, scope=scope_arg,
                    offset=a.offset, max_chars=budget, full=a.completo,
                )
            data = tables.list_tables(
                index, allowed_paths=role, scope=scope_arg,
                offset=a.offset, max_chars=None, full=True,
            )
            return tables.format_list(data, max_chars=budget, full=a.completo)
        if not a.nome:
            raise AtlasError(f'table {action} requires a table name. Run `table list` first.')
        if action == 'schema':
            data = tables.table_schema(index, a.nome, allowed_paths=role)
            return data if a.json else tables.format_schema(data)
        if action in ('query', 'cerca'):
            from . import telemetry
            data = tables.query_table(
                index, a.nome, text=a.testo, where=a.where, exact=a.exact,
                min_vals=a.min_vals, max_vals=a.max_vals, joins=a.joins,
                group_by=a.group_by, sort=a.sort,
                limit=a.limit if a.limit is not None else 20, offset=a.offset,
                max_chars=a.max_chars if a.max_chars is not None else 8000,
                allowed_paths=role, guide=not a.no_guide,
            )
            of = data.get('outside_filter')
            _log_usage_safe(
                index, command='table_query', role=role, session_id=getattr(a, 'session_id', None),
                model=getattr(a, 'model', None),
                query=a.testo or '',
                filters=telemetry.redact_filters(index, table=a.nome, where=a.where, min_vals=a.min_vals, max_vals=a.max_vals, joins=a.joins),
                hit_count=data['returned'], conjunctive_hits=data.get('conjunctive_hits', data['returned']),
                outside_filter_hits=of['elsewhere_allowed'] if of else 0,
                outside_locations=of.get('top_locations', []) if of else [],
                bridges=data.get('bridges', []),
                ms=data.get('ms', 0.0),
            )
            return data if a.json else tables.format_query(data)
        if action in ('count', 'conta'):
            from . import telemetry
            data = tables.count_table(
                index, a.nome, text=a.testo, where=a.where, exact=a.exact,
                min_vals=a.min_vals, max_vals=a.max_vals, joins=a.joins,
                by=a.by, stats=a.stats, limit=a.limit if a.limit is not None else 50,
                allowed_paths=role, guide=not a.no_guide,
            )
            of = data.get('outside_filter')
            _log_usage_safe(
                index, command='table_count', role=role, session_id=getattr(a, 'session_id', None),
                model=getattr(a, 'model', None),
                query=a.testo or '',
                filters=telemetry.redact_filters(index, table=a.nome, where=a.where, min_vals=a.min_vals, max_vals=a.max_vals, joins=a.joins),
                hit_count=data['count'], conjunctive_hits=data['count'],
                outside_filter_hits=of['elsewhere_allowed'] if of else 0,
                outside_locations=of.get('top_locations', []) if of else [],
                ms=data.get('ms', 0.0),
            )
            return data if a.json else tables.format_count(data)
    from . import events, guides, memory, overview
    from .consult import consult
    from .view import explore, export, find, localize, read, report
    from .visuals import export_graph
    guided = lambda paths: guides.chain(index, paths, role=role) if not a.no_guide else None
    if a.command == 'panorama':
        if len(a.voci) > 3:
            raise AtlasError('overview takes at most FACET KEY VALUE.')
        scope = localize(index, [a.ambito])[0]
        if not a.voci:
            return overview.summary(index, scope, a.max_chars, a.json, role=role, full=a.completo, guide=not a.no_guide)
        data = overview.inventory(index, *a.voci, scope=scope, limit=a.limit, offset=a.offset, orphans=a.orfani,
                                  broken=a.rotti, to=localize(index, [a.verso])[0] if a.verso else None,
                                  source=localize(index, [a.da])[0] if a.da else None, metadata=a.metadati,
                                  every=a.tutti, by=a.per, timeline=a.tempo, role=role, full=a.completo, guide=not a.no_guide)
        return data if a.json else overview.render(data, a.max_chars)
    if a.command == 'precedente':
        from . import precedents
        if a.record:
            if a.id is not None or a.confirm_reuse is not None:
                raise AtlasError('Use --record with --sources, or ID with --case.')
            data = precedents.validate(json.loads(_payload(a.record, None)))
            return memory.add_note(index, json.dumps(data, ensure_ascii=False), data['case_id'], a.collega,
                                   author=a.author, kind='precedente')
        if a.id is None or a.collega:
            raise AtlasError('Use precedent ID --case FILE.json.')
        return precedents.compare(index, a.id, json.loads(_payload(a.case, a.case_json)), a.confirm_reuse, role=role)
    if a.command == 'studia':
        return study_command(a, index, role=role)
    if a.command == 'sintesi':
        return insight_command(a, index, role=role)
    if a.command == 'consulta':
        from . import telemetry
        t0 = time.perf_counter()
        scope_loc = localize(index, [a.ambito])[0]
        metrics = {}
        out = consult(index, a.richiesta, scope_loc, a.limit, a.max_chars,
                      a.related_limit, not a.no_graph, not a.no_guide, a.json, role=role, metrics_out=metrics)
        _log_usage_safe(
            index, command='consult', role=role, session_id=getattr(a, 'session_id', None),
            model=getattr(a, 'model', None),
            query=a.richiesta, filters=telemetry.redact_filters(index, scope=scope_loc),
            hit_count=metrics.get('hit_count', 0), conjunctive_hits=metrics.get('conjunctive_hits', 0),
            outside_filter_hits=metrics.get('outside_filter_hits', 0),
            outside_locations=metrics.get('outside_locations', []),
            bridges=metrics.get('bridges', []),
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=metrics.get('refs_read', []),
        )
        return out
    if a.command == 'esplora':
        a.riferimento = localize(index, [a.riferimento])[0]
        if not a.richiesta:
            data = explore(index, a.riferimento, a.max_chars, a.offset, a.json, role=role)
            guidance = guided([guides.scope_of(index, a.riferimento, role=role)])
            if a.json:
                return data | {'guidance': guidance}
            return (guides.format_chain(guidance) if guidance else '') + data
        a.command, a.ambito, a.limit = 'cerca', a.riferimento, 6
        a.max_chars = a.max_chars or 1600
        a.tutti, a.edizione = False, None
        return query(a, index, role=role)
    if a.command == 'cerca':
        from . import telemetry
        t0 = time.perf_counter()
        a.ambito = localize(index, [a.ambito])[0]
        metrics = {}
        res = find(index, a.richiesta, a.ambito, a.limit, a.max_chars, a.json, a.tutti, a.offset, a.edizione,
                   role=role, metrics_out=metrics)
        refs = metrics.get('refs_read', [])
        relations = memory.related(index, refs, a.related_limit, role=role) if refs and not a.no_graph else None
        guidance = guided(metrics.get('fonti', []) + [guides.scope_of(index, a.ambito, role=role)])
        of = metrics.get('outside_filter')
        _log_usage_safe(
            index, command='search', role=role, session_id=getattr(a, 'session_id', None),
            model=getattr(a, 'model', None),
            query=a.richiesta, filters=telemetry.redact_filters(index, scope=a.ambito),
            hit_count=metrics.get('hit_count', 0), conjunctive_hits=metrics.get('conjunctive_hits', 0),
            outside_filter_hits=of['elsewhere_allowed'] if of else 0,
            outside_locations=of.get('top_locations', []) if of else [],
            bridges=metrics.get('bridges', []),
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=refs,
        )
        if a.json:
            res['related'], res['guidance'] = relations, guidance
            return res
        return (guides.format_chain(guidance) if guidance else '') + (memory.format_related(relations) if relations else '') + res
    if a.command == 'leggi':
        from . import telemetry
        t0 = time.perf_counter()
        a.riferimenti = localize(index, a.riferimenti)
        metrics = {}
        res = read(index, a.riferimenti, a.max_chars, a.offset, a.verifica, a.json, a.vicini, a.sezione,
                   role=role, metrics_out=metrics)
        hit_count = metrics.get('hit_count', 0)
        _log_usage_safe(
            index, command='read', role=role, session_id=getattr(a, 'session_id', None),
            model=getattr(a, 'model', None),
            query='', filters={}, hit_count=hit_count, conjunctive_hits=hit_count,
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=metrics.get('refs_read', []),
        )
        guidance = guided(metrics.get('fonti', []))
        if a.json:
            given = set()
            for record in res:
                is_tab = str(record.get('ref', '')).startswith('table:')
                record['related'] = (memory.related(index, [record['ref']], a.related_limit, role=role)
                                     if (not a.no_graph and not is_tab and record.get('status') != 'skipped_twin') else None)
                # Each guide once per response, on the first record it applies to.
                own = guides.chain(index, [record['fonte']], role=role) if guidance else None
                if own:
                    own['items'] = [g for g in own['items'] if g['scope'] not in given]
                    given.update(g['scope'] for g in own['items'])
                record['guidance'] = own
            return res
        refs = metrics.get('prose_refs', [])
        relations = memory.related(index, refs, a.related_limit, role=role) if refs and not a.no_graph else None
        return (guides.format_chain(guidance) if guidance else '') + (memory.format_related(relations) if relations else '') + res
    if a.command == 'guida':
        if a.list_all:
            return guides.listing(index, role=role)
        if a.expires is not None and a.alert is None:
            raise AtlasError('--expires requires --alert TEXT.')
        if a.alert is not None and a.expires is None:
            raise AtlasError('--alert requires --expires ISO_UTC.')
        if a.for_role and not (a.alert is not None or a.clear_expired):
            raise AtlasError('--for-role applies to --alert or --clear-expired.')
        if a.for_role and a.ambito is not None:
            raise AtlasError('Cannot combine a folder scope with --for-role; role alerts are stored in roles/<name>.md.')
        mut_ops = sum((a.set_text is not None, a.set_file is not None, a.remove, a.alert is not None, a.clear_expired))
        if mut_ops > 1:
            raise AtlasError('Use one of --set, --set-file, --remove, --alert, or --clear-expired.')
        if a.alert is not None:
            target_scope = '' if a.for_role else localize(index, [a.ambito or 'root'])[0]
            return guides.add_alert(index, target_scope, a.alert, a.expires, a.author, for_role=a.for_role)
        if a.clear_expired:
            target_scope = None if (a.for_role or a.ambito is None) else localize(index, [a.ambito])[0]
            return guides.clear_expired(index, target_scope, a.author, for_role=a.for_role)
        if a.set_text is not None or a.set_file is not None or a.remove:
            text = '' if a.remove else a.set_text if a.set_text is not None else a.set_file.read_text(encoding='utf-8-sig')
            return guides.save(index, localize(index, [a.ambito or 'root'])[0], text, a.author)
        data = guides.show(index, localize(index, [a.ambito or 'root'])[0], role=role)
        return data if a.json else guides.format_chain(data) or 'No guidance for this scope or the folders above it.'
    if a.command == 'stato':
        result = report(index, role=role)
        result['notes'] = [{k: n[k] for k in ('id', 'status', 'active', 'stale_bindings', 'rebind_proposals', 'linked_passages')}
                           for n in memory.notes(index, role=role)]
        result['last_event'] = events.read(index, 0, 1)['last_seq'] if (role is None or role.allows_events) else None
        result['guides'] = guides.listing(index, role=role)
        if role is not None:
            result['role'] = role.name
        if a.json:
            return result
        not_ext = sum(s['status'] not in ACCOUNTED_STATES for s in result['fonti'])
        extra = []
        if result.get('tabular_sources'):
            extra.append(f"{result['tabular_sources']} tabular (tables.sqlite)")
        if result.get('skipped_twins'):
            extra.append(f"{result['skipped_twins']} skipped twin(s)")
        elif result.get('cross_format_twins'):
            extra.append(f"{len(result['cross_format_twins'])} cross-format twin pair(s) detected")
        if result.get('candidate_notices'):
            extra.append(f"{len(result['candidate_notices'])} candidate notice(s) for review")
        extra_str = (' · ' + ', '.join(extra)) if extra else ''
        return (f"{len(result['fonti'])} sources; {not_ext} not extracted{extra_str}.\n"
                f"Coverage: {index / 'copertura.md'}\nNotes: {len(result['notes'])}; "
                f"with bindings to review: {sum(bool(n['stale_bindings']) for n in result['notes'])} (notes --review).")
    if a.command == 'esporta':
        if a.output is not None:
            out_dir = a.output.resolve()
            if out_dir == index.resolve() or out_dir.is_relative_to(index.resolve()):
                raise AtlasError('--output must point outside the index directory (_atlas).')
            return export_graph(index, role=role, output_dir=out_dir)
        return export(index, a.limit)
    if a.command in ('annota', 'collega'):
        result = memory.add_note(index, a.testo if a.command == 'annota' else a.nota,
                                 a.titolo if a.command == 'annota' else a.ancora,
                                 a.collega if a.command == 'annota' else [a.origine],
                                 a.verso if a.command == 'annota' else [a.destinazione],
                                 a.author, a.status, a.tipo, a.expires)
        try:
            result['visuals'] = export_graph(index)
        except (AtlasError, OSError) as exc:
            result['visualization_warning'] = 'Note saved; graph export failed: ' + str(exc)
        return result
    if a.command == 'dipendenze':
        if not 1 <= a.limit <= 1000:
            raise AtlasError('--limit must be 1–1000.')
        result = memory.related(index, localize(index, a.riferimenti), a.limit, role=role)
        return result if a.json else memory.format_related(result) or 'No recorded links. This does not prove independence.'
    if a.command == 'appunti':
        if sum(x is not None for x in (a.revoke, a.rebind, a.import_file)) > 1:
            raise AtlasError('Use one of --revoke, --rebind or --import.')
        if a.revoke is not None or a.rebind is not None or a.import_file is not None:
            if a.revoke is not None:
                result = memory.revoke(index, a.revoke, a.author)
            elif a.rebind is not None:
                result = memory.accept_rebind(index, a.rebind, a.author)
            else:
                result = memory.import_notes(index, a.import_file, a.author, a.keep_status)
            try:
                export_graph(index)
            except (AtlasError, OSError) as exc:
                result['visualization_warning'] = 'Memory change saved; graph export failed: ' + str(exc)
            return result
        if a.review:
            return memory.review(index, role=role)
        return memory.notes(index, a.id, role=role)
    if a.command == 'eventi':
        if role is not None and not role.allows_events:
            raise AtlasError('Not found: events')
        if a.verify:
            return events.verify(index)
        if not 1 <= a.limit <= 1000 or a.since < 0:
            raise AtlasError('--limit must be 1–1000 and --since non-negative.')
        if a.days is not None and a.days < 1:
            raise AtlasError('--days must be >= 1.')
        return events.read(index, a.since, a.limit, days=a.days, kind=a.kind)
    if a.command == 'grafo':
        if a.rebuild:
            from .graph import build_dependencies
            build_dependencies(index, verify=bool(getattr(a, 'verifica', False)))
            memory.backup(index)
        out_dir = a.output.resolve() if a.output is not None else None
        if out_dir is not None and (out_dir == index.resolve() or out_dir.is_relative_to(index.resolve())):
            raise AtlasError('--output must point outside the index directory (_atlas).')
        return export_graph(index, role=role, output_dir=out_dir)
    raise AtlasError('Unknown command.')


def _payload(file, inline):
    """A JSON argument given as a file (`-` for standard input) or, by the MCP server, as text."""
    if inline is not None:
        return inline
    return sys.stdin.read() if str(file) == '-' else Path(file).read_text(encoding='utf-8-sig')


def study_command(a, index, role=None):
    from . import readings
    from .view import localize
    if role is not None and role.exposure.get('readings', False) is False:
        raise AtlasError('Not found: study')
    if sum((_given(a, 'define', 'define_json'), _given(a, 'record', 'record_json'), _given(a, 'revoke'),
            _given(a, 'confirm'), _given(a, 'alias'), a.show)) > 1:
        raise AtlasError('Use one of --define, --record, --revoke, --confirm, --alias or --show.')
    if a.lente is None:
        if mutates(a) or a.show:
            raise AtlasError('Name the lens: study LENS …')
        found = readings.lenses(index, role=role)
        return found if a.json else readings.render_lenses(found)
    if _given(a, 'define', 'define_json'):
        return readings.define(index, a.lente, _payload(a.define, a.define_json), a.author if a.author != 'agent' else 'owner')
    if _given(a, 'record', 'record_json'):
        return readings.record(index, a.lente, _payload(a.record, a.record_json), a.author)
    if a.revoke:
        return readings.revoke_facts(index, a.revoke, a.author)
    if a.confirm:
        if a.author == 'agent':
            raise AtlasError('Confirming is a person\'s decision: give their name with --author.')
        return readings.confirm_facts(index, a.confirm, a.author)
    if a.alias:
        if '=' not in a.alias or not a.kind:
            raise AtlasError('Use --alias "OTHER NAME=SUBJECT" --kind KIND.')
        other, subject = a.alias.split('=', 1)
        return readings.alias(index, a.lente, a.kind, other, subject, a.author)
    if a.show:
        data = readings.show(index, a.lente, role=role)
        return data if a.json else json.dumps(data, ensure_ascii=False, indent=2)
    return readings.study(index, a.lente, a.max_chars, localize(index, [a.ambito])[0], a.json, role=role)


def insight_command(a, index, role=None):
    from . import readings
    if role is not None and role.exposure.get('readings', False) is False:
        raise AtlasError('Not found: insight')
    if sum((_given(a, 'add', 'add_json'), a.react is not None, a.revoke is not None)) > 1:
        raise AtlasError('Use one of --add, --react or --revoke.')
    if _given(a, 'add', 'add_json'):
        return readings.add_insight(index, _payload(a.add, a.add_json), a.author)
    if a.react is not None:
        if a.id is None or not a.verdict or a.author == 'agent':
            raise AtlasError('An answer names the insight, a verdict and the person who gives it: '
                             'insight ID --react "their words" --verdict agree|partly|disagree --author NAME.')
        return readings.react(index, a.id, a.verdict, a.react, a.author)
    if a.revoke is not None:
        return readings.revoke_insight(index, a.revoke, a.author)
    found = readings.insights(index, a.id, a.lens, role=role)
    return found if a.json else readings.render_insights(found, a.max_chars)


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    args = parser().parse_args(argv)
    try:
        result = run(args)
        if result is not None:
            print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2))
        return int(getattr(args, '_exit_code', 0))
    except (AtlasError, OSError, sqlite3.Error, ValueError, KeyError) as exc:
        if args.command not in ('doctor', 'init', 'inizia'):
            try:
                err_index = get_index(args)
                if (err_index / 'atlas.sqlite').is_file():
                    _log_error_safe(
                        err_index,
                        command=args.command,
                        role=getattr(args, 'role', None) or 'admin',
                        session_id=getattr(args, 'session_id', None),
                        error_kind=type(exc).__name__,
                        message=str(exc),
                    )
            except Exception:
                pass
        print('Synapse KB: ' + str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print('Synapse KB: interrupted. Run status and update before continuing.', file=sys.stderr)
        return 130
