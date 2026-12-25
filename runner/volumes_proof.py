"""Dowód, że dwie bazy GI znaczą to samo (runner.volumes): każdy wiersz każdej tabeli i każdy wynik czytelników.

python -m runner.volumes_proof PRZED PO --edition RRRR-MM-DD [--edition …] [--history 200]
Obie bazy tylko do odczytu. Wypisuje liczby i nazwy różnic, bez treści rekordów; kod 1 przy pierwszej różnicy czegokolwiek.
Czytelnicy: pakiet dnia (`brief`), plan redakcji i luki na cutoff (z nich powstaje pakiet dostawy), eksport portalu v1 i v2,
dziennik sd-audit/1 i /2, pokrycie oraz wszystkie ścieżki prywatnego API, także wszystkie strony list i historia rekordów."""
import argparse
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sys

from gi_sources import AUDIT_CONTRACT, AUDIT_CONTRACT_V2, briefing, portal_contract_v2
from gi_sources.api import PREFIX, Api
from gi_sources.audit_export import export_rows
from gi_sources.coverage import coverage_matrix
from gi_sources.incomplete import unrecovered_details
from gi_sources.newsroom import build_feed, edition_window
from gi_sources.portal_export import build_export
from gi_sources.registry import build_adapters
from gi_sources.store import SourceStore, parse_utc
from .volumes import differences, digest

PAGE = 200
# listy API czytane do końca: (ścieżka, stałe parametry)
PAGED = (('/changes', {'all': '1'}), ('/changes', {}), ('/events', {}), ('/poland/government/projects', {}), ('/search', {'q': 'ustaw'}),
         ('/poland/sejm/votings', {}), ('/poland/sejm/processes', {}), ('/poland/legislation/lifecycle', {}),
         ('/poland/sejm/interpellations', {}), ('/poland/law/acts', {}), ('/ecosystem/audit', {}))
SINGLE = ('/status', '/coverage', '/ecosystem/module-status', '/poland/sejm/overview', '/poland/sejm/sittings', '/poland/sejm/mps',
          '/economy/poland', '/economy/series')


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def answers(path, editions, history):
    """{nazwa wyniku: skrót} wszystkiego, co czytelnicy mówią o tej bazie. Zegar stały: koniec danych bazy."""
    path, adapters, out = Path(path).resolve(), build_adapters(), {}        # magazyn i API otwierają bazę tylko pełną ścieżką
    public = {sid for sid, adapter in adapters.items() if adapter.rights.public_projection == 'ALLOW'}
    with SourceStore(path, readonly=True) as store:
        now = parse_utc(store.db.execute('SELECT MAX(finished_at) FROM runs').fetchone()[0])
        for day in editions:
            since, until = edition_window(day)
            seen = min(now, parse_utc(until))
            out[f'{day} pakiet dnia'] = sha(brief := briefing.build_brief(store, adapters, since=since, now=seen))
            out[f'{day} pakiet dnia (md)'] = sha(briefing.render_markdown(brief))
            for clock in (seen, now):           # w chwili zamknięcia i odtworzone później (record_at, stan źródeł na cutoff)
                out[f'{day} plan {clock:%d.%m %H:%M}'] = sha(build_feed(store, adapters, edition=day, now=clock))
            out[f'{day} stan źródeł'] = sha(store.source_states_at(until))
            out[f'{day} porzucone szczegóły'] = sha(unrecovered_details(store, since, until))
            export = build_export(store, adapters, now=seen, permitted=public, edition=day)
            out[f'{day} portal v1'] = sha(export)
            index = {key: value for key, value in export.items() if key != 'countries'} | {'countries_available': sorted(export['countries'])}
            out[f'{day} portal v2'] = sha(portal_contract_v2.upgrade(index, now=seen))
        out['pokrycie'] = sha(coverage_matrix(store, now, adapters))
        for schema in (AUDIT_CONTRACT, AUDIT_CONTRACT_V2):
            out[schema] = sha(list(export_rows(store, since=None, schema=schema)))
        ids = [row[0] for row in store.db.execute('SELECT canonical_id FROM records ORDER BY revision DESC, canonical_id')]
        votings = store.db.execute("SELECT json_extract(payload_json,'$.sitting'), json_extract(payload_json,'$.voting_number') FROM records "
                                   "WHERE record_type='sejm_voting' ORDER BY occurred_at, canonical_id").fetchall()
        single = {kind: [row[0] for row in store.db.execute('SELECT canonical_id FROM records WHERE record_type=? ORDER BY 1', (kind,))]
                  for kind in ('sejm_process', 'legal_act', 'government_project')}
        members = [row[0] for row in store.db.execute('SELECT DISTINCT mp_id FROM voting_votes ORDER BY 1')]
        series = [row[0] for row in store.db.execute('SELECT series_id FROM series ORDER BY 1')]
    api = Api(path, adapters, now=lambda: now)

    def ask(path, **query):
        status, body = api.get(PREFIX + path, query)
        if status == 503:                                # an unreadable file is no answer: two of them are not two equal ones
            raise RuntimeError('API %s: %s' % (path, body['error']))
        return [status, body]

    def whole(path, **fixed):
        offset, total = 0, hashlib.sha256()
        while offset is not None:
            status, body = answer = ask(path, limit=str(PAGE), offset=str(offset), **fixed)
            data = body.get('data') or {}
            following = data.get('next_offset')
            counted = {'/ecosystem/audit': 'events', '/editorial/brief/list': 'items'}.get(path)
            if (status != 200 or data.get('truncated') or
                    (following is not None and following <= offset) or
                    (counted and following is None and data['offset'] + len(data[counted]) < data['total'])):
                raise RuntimeError('Incomplete API page %s at %d' % (path, offset))
            total.update(sha(answer).encode())
            offset = following
        return total.hexdigest()
    for path_ in SINGLE:
        out['API ' + path_] = sha(ask(path_))
    for path_, fixed in PAGED:
        out[f'API {path_} {sha(fixed)[:4]}'] = whole(path_, **fixed)
    for day in editions:
        since, until = edition_window(day)
        out[f'API {day} listy pakietu'] = sha([whole('/editorial/brief/list', list=name, since=since, until=until) for name in briefing.LIST_NAMES])
        out[f'API {day}'] = sha([ask('/editorial/newsroom', date=str(day)), ask('/overview/current', date=str(day)),
                                 ask('/poland/sejm/overview', date=str(day)), ask('/editorial/brief', since=edition_window(day)[0]),
                                 ask('/calendar', **{'from': str(day), 'to': str(day + timedelta(days=30))})])
    step = lambda items: items[::max(1, len(items) // history)] if history else items  # noqa: E731
    out[f'API historia {len(step(ids))} rekordów'] = sha([ask('/records/history', id=one) for one in step(ids)])
    for kind, route in (('sejm_process', lambda one: ask('/poland/sejm/processes/' + one.rsplit(':', 1)[-1])),
                        ('legal_act', lambda one: ask('/poland/law/acts/' + one.removeprefix('eli:'))),
                        ('government_project', lambda one: ask('/poland/government/project', id=one))):
        out[f'API {len(step(single[kind]))} {kind}'] = sha([route(one) for one in step(single[kind])])
    out[f'API {len(step(votings))} głosowań z głosami'] = sha([ask(f'/poland/sejm/votings/{a}/{b}') for a, b in step(votings)])
    out[f'API {len(step(members))} posłów'] = sha([ask(f'/poland/sejm/mps/{one}', limit='200') for one in step(members)])
    out[f'API {len(step(series))} serii'] = sha([ask('/economy/observations', id=one, revisions='1') for one in step(series)])
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--edition', type=date.fromisoformat, action='append', required=True)
    parser.add_argument('--history', type=int, default=200, help='ile rekordów każdego rodzaju zapytać po jednym; 0 = wszystkie')
    args = parser.parse_args(argv)
    one, other = digest(args.before), digest(args.after)
    wrong = differences(one, other)
    before, after = (answers(path, args.edition, args.history) for path in (args.before, args.after))
    wrong_answers = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    print(json.dumps({'identical': not wrong and not wrong_answers, 'rows': sum(n for n, _ in one['tables'].values()),
                      'tables': len(one['tables']), 'different_tables': wrong, 'answers': len(before), 'different_answers': wrong_answers},
                     ensure_ascii=False, indent=1))
    return 1 if wrong or wrong_answers else 0


if __name__ == '__main__':
    sys.exit(main())
