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
- sierota (zapis przerwany przed metą albo przegrany z drugim piszącym) zostaje w spisie. Po ORPHAN_AFTER, przy zegarze dobrym co do
  godziny, jej pisarz na pewno już nie działa: przechodzi do `retired` i znika w następnym cyklu;
- gdy bramka odmawia nazwom g/ przy odczycie, zapisie albo usuwaniu (`refused`: każda nieoczekiwana odpowiedź poza 429 i 5xx),
  albo znane generacje zajęłyby ponad SPACE_LIMIT, cykl zapisuje w A/B jak dotąd i ostrzega. Bez bazy do pracy nie zapisuje nic:
  gdy bramka nie oddaje części bieżącej generacji, kończy się kodem 1 albo 3. Gdy odczyt zwrotny zawiedzie już w tym układzie,
  cykl kończy się kodem 5, a meta zostaje bez zmian.
Koszt cyklu przy P częściach: P + 2 zapisy, P usunięć, 2P + 7 odczytów (xz-ab: P + 1, 0, P + 4). W KV leży najwyżej pięć generacji
naraz i resztki przerwanych zapisów, razem do SPACE_LIMIT, a do tego dwa sloty A/B: najwyżej ok. 650 MB.
Podsumowanie cyklu: `generations` {kept: numery trzech generacji, slots: ich nazwy, po których znajdzie się części, gdy zginie sama
meta, deleted: usunięte klucze, retired, pending}, `generations_hold` (powód zapisu w A/B), `meta_visible` (czy odczyt po zapisie
pokazał nową metę; `true` nie dowodzi, że chwilę później nie zastąpił jej drugi piszący, tak samo jak w xz-ab).

Wyłączenie: GI_DB_LAYOUT=xz-ab. Następny cykl zapisuje najnowszą bazę w A/B, a prev_store wskazuje jeszcze ostatnią generację
xz-gen; trzeci zostawia metę i magazyn w postaci xz-ab (później, gdy w spisie czeka młodsza niż godzina sierota). Kod sprzed
xz-gen odmawia odczytu mety gi-db/3 (cykl: kod 3, nic nie zapisuje), a bramka sprzed zmiany nie odda nazw g/, więc przed ich
cofnięciem trzeba układ wyłączyć i poczekać, aż z podsumowania udanego cyklu zniknie `generations` (nieudany też go nie ma, a baza
za duża na magazyn zatrzymuje sprzątanie: cykl kończy się przed pierwszym zapisem w g/). Gdy pierwszy cykl po włączeniu
zginął przed metą i układ od razu wyłączono, meta A/B o tej próbie nie wie: `generations` się nie pojawia, a jej części i spis
leżą w KV do następnego włączenia.

Czego klient sam nie zapewni: bramka sprawdza If-Generation odczytem przed zapisem, a KV pokazuje zmiany z opóźnieniem, więc dwaj
piszący w tej samej chwili mogą oboje dostać zgodę. Zostaje wtedy jeden cały komplet (późniejszy), drugi staje się sierotą,
a przegrany zwykle widzi to po odczycie mety. Wyłączność piszącego wymusi dopiero magazyn z atomowym warunkiem. Bez listy kluczy
nie da się też znaleźć generacji, której wpis przepadł: drugi zapisał spis odczytany przed nim, a pisarz zginął albo zobaczył
jeszcze własną metę i się nie dopisał.
Trzecia generacja w slocie A/B (pierwsza doba po włączeniu) nie ma własnej nazwy: przerwany zapis zastępczy w A/B może ją zepsuć.
Meta wskazuje ją wtedy do zmiany doby, a cykl tego nie zgłasza; pokaże to `dbstore check-all`. Dwie nowsze są całe.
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


def refused(error):
    """Bramka nie przyjmuje nazwy albo metody: każda nieoczekiwana odpowiedź, także DELETE bez 204, poza awarią (429, 5xx, sieć).
    501 to odmowa: metoda nieznana."""
    code = error.http_status
    return code is not None and code != 429 and (code < 500 or code == 501)


class Unavailable(Exception):
    """Ten cykl nie może zapisać generacji xz-gen (odmowa bramki albo SPACE_LIMIT) — zapis w A/B."""


class NotConfirmed(Exception):
    """Zapisanej generacji nie da się odczytać z powrotem w całości — meta na nią nie wskaże."""


class Pending:
    """Spis zapisów w toku (PENDING): {slot, parts, bytes, run, at} każdej zaczętej generacji. `stored` — wpisy w KV ([] bez spisu,
    None przy nieczytelnym), `open` — te, których wczytana meta nie rozlicza: ani ich nie wymienia, ani nie ma ich w `retired`,
    `refusal` — odmowa odczytu spisu; mogą w nim być wpisy, więc nic go wtedy nie zastępuje ani nie usuwa.
    KV przez bramkę nie ma listy kluczy, więc to jedyny ślad po zapisie przerwanym przed metą."""

    def __init__(self, kv, put, meta):
        self.kv, self._put, self.stored, self.refusal = kv, put, [], None
        try:
            self.stored = self._read(kv.get)
        except KVError as e:
            if not refused(e):
                raise
            self.refusal = e
        known = {*dbstore.generation_refs(meta), *(e['slot'] for e in dbstore.retired(meta))}
        # wpis z przyszłości (zły zegar piszącego) liczy się od teraz: zestarzeje się jak każdy inny, a żywy ma tę samą ochronę
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        self.open = [{**e, 'at': min(e['at'], now, key=dbstore._when)} for e in self.stored or [] if e['slot'] not in known]

    def put(self, key, data):
        try:
            self._put(key, data)
        except Conflict:                     # części i spis nie mają warunku, więc 409 to odmowa, a nie cudza meta
            raise KVError(f'zapis {key}: HTTP 409', 409) from None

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
        if self.refusal:
            raise self.refusal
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
        if refused(e):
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
    if not own and not (enabled and pending.refusal):       # odmowę spisu przy włączonym układzie ogłosił już powód zapisu w A/B
        # bez własnego zapisu w g/ nikt inny nie wykreśliłby wpisów już rozliczonych
        try:                                 # zostaje wpis generacji, którą meta A/B jeszcze wskazuje: dawny kod wypchnie ją bez śladu
            pending.save(*(e for e in pending.stored or () if e['slot'] in refs))
        except KVError as e:
            problem = problem or str(e)
    now = dbstore._when(new_meta['at'])
    orphans = [e for e in pending.open if (now - dbstore._when(e['at'])).total_seconds() > ORPHAN_AFTER]
    dbstore.retire({**meta, 'retired': left}, new_meta, orphans)
    waiting = [e for e in pending.open if e['slot'] not in refs and e not in orphans]
    info = {'kept': [m['generation'] for m in (new_meta, new_meta.get('prev_store'), kept) if m],
            'slots': [new_meta[field]['slot'] for field in dbstore.POINTED.values() if field in new_meta], 'deleted': deleted,
            'retired': len(new_meta['retired']), 'pending': len(waiting), **({'clean_error': problem} if problem else {})}
    if not (new_meta['retired'] or waiting or refs or problem):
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
