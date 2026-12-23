"""Układ xz-gen (V51 GI-015, GI-016, IND-009): każda generacja bazy GI w KV pod własną, nigdy nienadpisywaną nazwą.
Przygotowany i wyłączony: zapisuje tak dopiero GI_DB_LAYOUT=xz-gen (domyślnie xz-ab). Tylko biblioteka standardowa.

xz-ab co cykl nadpisuje starszy z dwóch slotów: przerwany zapis niszczy poprzednią generację, dwaj piszący niszczą sobie świeżo
zatwierdzoną, a po dwóch złych cyklach nie zostaje żadna dobra. Zasady xz-gen:
- każda próba zapisu losuje nazwę `gi/db/g/<generacja>-<16 hex>/<i>.xz`; pod żadną z nich nikt nie pisze drugi raz;
- kolejność: spis zapisów w toku (PENDING), części, pełny odczyt zwrotny nowej generacji, sprzątanie, na końcu meta —
  warunkowo i z odczytem potwierdzającym. Do tej chwili obowiązuje dawna meta i całe jest wszystko, co wymienia;
- meta wymienia trzy generacje: `store`, `prev_store` (ten cykl właśnie na niej pracował, więc ją w całości odczytał) i
  `third_store` — ostatnią z wcześniejszej doby UTC według czasu danych, a dopóki takiej nie ma, najstarszą znaną. Przed awansem
  na trzecią generacja jest jeszcze raz czytana i sprawdzana w całości;
- `retired` w mecie to generacje, które z niej wypadły. Usuwa je dopiero następny cykl, z mety, którą sam wczytał razem z całą
  wskazaną przez nią bazą i która tuż przed usuwaniem nadal obowiązuje, cała, nie tylko jej numer (inaczej konflikt, kod 4) —
  nic nie znika, zanim nowsza generacja nie jest potwierdzona;
- sierota (zapis przerwany przed metą albo przegrany z drugim piszącym) zostaje w spisie. Po ORPHAN_AFTER jej pisarz na pewno już
  nie działa: przechodzi do `retired` i znika w następnym cyklu;
- gdy bramka nie przyjmuje nazw g/, nie oddaje ich albo nie usuwa (potwierdzeniem jest tylko 204), albo znane generacje zajęłyby
  ponad SPACE_LIMIT, cykl zapisuje w A/B jak dotąd i ostrzega. Gdy odczyt zwrotny zawiedzie już w tym układzie, cykl kończy się
  kodem 5, a meta zostaje bez zmian.
Koszt cyklu przy P częściach: P + 2 zapisy, P usunięć, 2P + 6 odczytów (xz-ab: P + 1, 0, P + 3); w KV leży najwyżej pięć generacji
naraz, sloty A/B i ewentualne sieroty.
Podsumowanie cyklu: `generations` {kept: numery trzech generacji, deleted: usunięte klucze, retired, pending}, `generations_hold`
(powód zapisu w A/B), `meta_visible` (czy odczyt po zapisie pokazał nową metę).

Wyłączenie: GI_DB_LAYOUT=xz-ab. Następny cykl zapisuje najnowszą bazę w A/B, a prev_store wskazuje jeszcze ostatnią generację
xz-gen; trzeci zostawia metę i magazyn w postaci xz-ab (później, gdy w spisie czeka młodsza niż godzina sierota). Kod sprzed
xz-gen odmawia odczytu mety gi-db/3 (cykl: kod 3, nic nie zapisuje), a bramka sprzed zmiany nie odda nazw g/, więc przed ich
cofnięciem trzeba układ wyłączyć i poczekać, aż z podsumowania cyklu zniknie `generations`.

Czego klient sam nie zapewni: bramka sprawdza If-Generation odczytem przed zapisem, a KV pokazuje zmiany z opóźnieniem, więc dwaj
piszący w tej samej chwili mogą oboje dostać zgodę. Zostaje wtedy jeden cały komplet (późniejszy), drugi staje się sierotą,
a przegrany zwykle widzi to po odczycie mety. Wyłączność piszącego wymusi dopiero magazyn z atomowym warunkiem. Bez listy kluczy
nie da się też znaleźć generacji, której wpis przepadł: pisarz zginął, a drugi zapisał spis odczytany przed jego wpisem.
"""
import json, secrets, time
from datetime import date, timezone

from . import dbstore
from .dbstore import META, PENDING, Inconsistent
from .kv import Conflict, KVError

SCHEMA = 'gi-db-pending/1'
ORPHAN_AFTER = 3600                       # s; cykl kończy operacje KV najpóźniej 28 min po starcie (cycle.CYCLE_BUDGET + KV_GRACE)
SPACE_LIMIT = 500 * dbstore.MIB           # z 1 GB konta; pięć generacji po pełnym pułapie części to 300 MiB
READBACK_WAITS = (5.0, 15.0, 45.0)        # s; razem ponad minutę, przez którą KV może pokazywać gdzie indziej dawny stan
REFUSED = (400, 403, 404, 405, 501)       # bramka nie zna nazwy albo metody; 429, 5xx i sieć to awaria, nie odmowa


class Unavailable(Exception):
    """Ten cykl nie może zapisać generacji xz-gen (odmowa bramki albo SPACE_LIMIT) — zapis w A/B."""


class NotConfirmed(Exception):
    """Zapisanej generacji nie da się odczytać z powrotem w całości — meta na nią nie wskaże."""


class Pending:
    """Spis zapisów w toku (PENDING): {slot, parts, bytes, run, at} każdej zaczętej generacji. `stored` — wpisy w KV ([] bez spisu,
    None przy nieczytelnym), `open` — te, których wczytana meta nie rozlicza: ani ich nie wymienia, ani nie ma ich w `retired`.
    KV przez bramkę nie ma listy kluczy, więc to jedyny ślad po zapisie przerwanym przed metą."""

    def __init__(self, kv, put, meta):
        self.kv, self.put, self.stored = kv, put, self._read(kv.get)
        known = {*dbstore.generation_refs(meta), *(e['slot'] for e in dbstore.retired(meta))}
        self.open = [e for e in self.stored or [] if e['slot'] not in known]

    @staticmethod
    def _read(get):
        blob = get(PENDING)
        if blob is None:
            return []
        try:
            doc = dbstore.strict_json_loads(blob)
            good = doc['schema'] == SCHEMA and all(dbstore.is_entry(e) and dbstore._when(e['at']).tzinfo for e in doc['writes'])
            return doc['writes'] if good else None
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return None

    def save(self, *more):
        """W KV zostają wpisy nierozliczone i `more`; pusty spis znika."""
        entries = [*self.open, *more]
        if entries != self.stored:
            if entries:
                self.put(PENDING, json.dumps({'schema': SCHEMA, 'writes': entries}).encode())
            else:
                self.kv.delete(PENDING)
        self.open = self.stored = entries

    def remember(self, entry):
        """Po przegranym zapisie: własny wpis ma zostać w spisie także wtedy, gdy drugi piszący zastąpił spis swoim. Części nie są
        usuwane od razu — utracona odpowiedź na zapis mety mogła być zatwierdzeniem. Zwraca, czy wpis jest w spisie."""
        try:
            self.stored = self._read(self.kv.get)
            self.open = self.stored or []
            if entry not in self.open:
                self.save(entry)
        except KVError:
            return False
        return True


def unreadable(get, generation):
    """None, gdy całą generację da się odczytać i wszystkie sumy się zgadzają; inaczej powód. KV bywa spóźnione, stąd ponowienia."""
    for wait in (*READBACK_WAITS, None):
        try:
            dbstore.read_db(get, generation)
            return None
        except Inconsistent as e:
            if wait is None:
                return str(e)
        time.sleep(wait)


def write(kv, pending, meta, new_meta, chunks):
    """Zapisuje `chunks` jako nową generację pod własną nazwą i potwierdza ją pełnym odczytem. Zwraca (store, wpis w spisie)."""
    def name():
        return f"g/{new_meta['generation']}-{secrets.token_hex(8)}"
    store, parts, entering = *dbstore.manifest(name(), chunks), dbstore.layout(meta) != 'xz-gen'
    entry = {'slot': store['slot'], 'parts': len(parts), 'bytes': store['stored_bytes'], 'run': new_meta['run'], 'at': new_meta['at']}
    stored = sum(e['bytes'] for e in (*dbstore.generation_refs(meta).values(), *dbstore.retired(meta), *pending.open, entry))
    if stored > SPACE_LIMIT:
        raise Unavailable(f'generacje razem z nową zajęłyby {stored} B > {SPACE_LIMIT} B')
    try:
        if entering:                         # bez działającego usuwania każda generacja zostałaby na zawsze
            kv.delete(dbstore.part_key(name(), 0))
        pending.save(entry)
        for key, data in parts:
            pending.put(key, data)
        problem = unreadable(kv.get, {**new_meta, 'store': store})
    except KVError as e:
        if e.http_status in REFUSED:
            raise Unavailable(str(e)) from None
        raise
    if problem:                              # w układzie, którego bazę ten cykl właśnie odczytał, to wada zapisu, a nie bramki
        raise Unavailable(f'odczyt zwrotny: {problem}') if entering else NotConfirmed(problem)
    return store, entry


def in_force(get, meta):
    """Czy w KV nadal obowiązuje wczytana meta: numer i wszystkie generacje, które wymienia. Sam numer (warunek bramki) nie wystarcza:
    dwaj piszący, którzy oboje dostali zgodę, zapisali różne mety o tym samym numerze."""
    blob, fields = get(META), ('generation', *dbstore.POINTED.values(), 'retired')
    try:
        current = {} if blob is None else dbstore.parse_meta(blob)
    except Inconsistent:
        return False
    return [current.get(k) for k in fields] == [meta.get(k) for k in fields]


def clean(kv, meta):
    """Usuwa generacje z `retired` wczytanej mety. Zwraca (wpisy na następny cykl, liczba usuniętych kluczy, powód przerwania)."""
    left, refs, deleted = dbstore.retired(meta), dbstore.generation_refs(meta), 0
    while left:
        if left[0]['slot'] not in refs:      # lista powstaje bez nich; druga zapora, gdyby metę zmieniono ręcznie
            try:
                for i in range(left[0]['parts']):
                    kv.delete(dbstore.part_key(left[0]['slot'], i))
                    deleted += 1
            except KVError as e:
                return left, deleted, str(e)
        left = left[1:]
    return left, deleted, None


def _day(generation):
    at = generation['data_at']
    return dbstore._when(at).astimezone(timezone.utc).date() if at else date.max


def third(get, meta):
    """third_store nowej mety: dotychczasowa trzecia albo generacja, która właśnie wypada z prev_store — gdy trzeciej jeszcze nie ma
    lub gdy ta była ostatnią ze swojej doby (następna, czyli wczytana bieżąca, jest już z późniejszej) i da się ją odczytać."""
    kept = meta.get('third_store')
    try:
        candidate = dbstore.pointed(meta, 'prev')
        if (not kept or _day(candidate) < _day(dbstore.pointed(meta, 'current'))) and not unreadable(get, candidate):
            return meta['prev_store']
    except (Inconsistent, KVError, ValueError):     # brak opisu, awaria odczytu albo nieczytelny czas: zostaje dotychczasowa
        pass
    return kept


def settle(kv, pending, meta, new_meta, enabled):
    """Tuż przed zapisem mety: uzupełnia new_meta (z gotowymi store i prev_store) o third_store i retired i usuwa to, co zbędne już
    we wczytanej mecie. Działa także po wyłączeniu układu i przy zapisie w A/B, dopóki w KV zostało coś z xz-gen. Conflict, gdy
    obowiązuje inna meta niż wczytana. Zwraca liczby do podsumowania cyklu."""
    kept, own = new_meta.pop('third_store', None), new_meta.get('store', {}).get('format') == dbstore.FORMAT_GEN
    if own:
        kept = third(kv.get, meta)
    elif not enabled or (kept or {}).get('format') != dbstore.FORMAT_GEN:
        kept = None                          # A/B ma dwie generacje, a slot A/B trzeciej i tak zajmie jeden z następnych zapisów
    if kept:
        new_meta['third_store'] = kept
    if not in_force(kv.get, meta):
        raise Conflict(META)
    left, deleted, problem = clean(kv, meta)
    refs = dbstore.generation_refs(new_meta)
    if not own:                              # bez własnego zapisu w g/ nikt inny nie wykreśliłby wpisów już rozliczonych
        try:                                 # zostaje wpis generacji, którą meta A/B jeszcze wskazuje: dawny kod wypchnie ją bez śladu
            pending.save(*(e for e in pending.stored or () if e['slot'] in refs))
        except KVError as e:
            problem = problem or str(e)
    now = dbstore._when(new_meta['at'])
    orphans = [e for e in pending.open if (now - dbstore._when(e['at'])).total_seconds() > ORPHAN_AFTER]
    dbstore.retire({**meta, 'retired': left}, new_meta, orphans)
    waiting = [e for e in pending.open if e['slot'] not in refs and e not in orphans]
    info = {'kept': [m['generation'] for m in (new_meta, new_meta.get('prev_store'), kept) if m], 'deleted': deleted,
            'retired': len(new_meta['retired']), 'pending': len(waiting), **({'clean_error': problem} if problem else {})}
    if not (new_meta['retired'] or waiting or refs):
        del new_meta['retired']              # nic z xz-gen nie zostało: meta i magazyn jak w xz-ab
    return info


def visible(get, written, new_meta):
    """Odczyt mety po zapisie: True — KV pokazuje ją (albo następną, zbudowaną na niej); False — obowiązuje inna, bez tej
    generacji (drugi piszący przeszedł ten sam warunek później); None — wciąż widać starszą albo nic, co niczego nie dowodzi."""
    for wait in (*READBACK_WAITS, None):
        try:
            blob = get(META)
            if blob == written:
                return True
            meta = dbstore.parse_meta(blob or b'')
            if new_meta['store']['slot'] in dbstore.generation_refs(meta):
                return True
            if meta['generation'] >= new_meta['generation']:
                return False
        except KVError:                      # także miniony termin KV: meta jest już zapisana, nie ma na co czekać
            return None
        except Inconsistent:
            pass
        if wait is not None:
            time.sleep(wait)
    return None
