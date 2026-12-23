# gi-runner

Zbieranie publicznych źródeł GI (Świat Dzisiaj) co 15 minut w GitHub Actions, bez komputera właściciela.
Repozytorium zawiera wyłącznie kod `gi_sources` i workflow — bez danych i bez sekretów. Baza między cyklami leży w Workers KV właściciela, dostępnej wyłącznie przez pośrednika z jednym wiązaniem do tej przestrzeni (sekret repozytorium, bez tokenu Cloudflare). Logi zawierają tylko liczby i statusy. Licencja: wszelkie prawa zastrzeżone (brak pliku LICENSE).

### Prywatny dziennik GI (GI-067, kandydat)

Domyślny eksport i API pozostają w formacie `sd-audit/1`. Odbiorcy z włączoną obsługą v2 mogą jawnie wybrać `audit-export --schema sd-audit/2 --out <prywatny-plik>` albo parametr `schema=sd-audit/2` w prywatnym API audytu. V2 podaje dokładną liczbę ponowień albo `UNKNOWN` i nie jest kontraktem publicznej projekcji. Wcześniejsze ID zdarzeń zachowują się tak samo: nie wolno podmieniać v1 przez v2 pod tym samym ID. Nie włączać v2 w istniejącym importerze przed odebraniem kompatybilnego odbiorcy.

### IND-008 — lokalny harmonogram GI (kandydat, Linux)

Istniejący silnik `gi_sources` może pracować na własnym trwałym pliku SQLite bez
GitHub Actions, Workers KV, Drive ani Sites. Nadzorca `runner.local_runtime`
korzysta z tego samego rejestru źródeł, parserów, budżetów, statusów, audytu i
mechanizmu należnych źródeł; nie implementuje drugiego kolektora.

**Nie uruchamiać na katalogu używanym przez produkcyjny cykl, `gi_sources serve`
lub inne procesy zapisujące.** Dopiero po autoryzowanym odbiorze operator zakłada
osobny prywatny katalog na trwałym dysku Linux (własność użytkownika, chmod 700).
Przykłady administracyjne, nie polecenie uruchomienia produkcji:

```sh
# Jawna inicjalizacja (lub adopcja istniejącej zweryfikowanej prywatnej kopii).
# Polecenie once wywoła realne źródła, jeśli slot i źródła są należne.
python -m runner.local_runtime --data-dir /private/gi-local --initialize once
# Kolejne uruchomienie na tej samej bazie; brak danych/ledgera jest błędem.
python -m runner.local_runtime --data-dir /private/gi-local watch
# Historia wykonania, bez fetchy i bez tworzenia kopii.
python -m runner.local_runtime --data-dir /private/gi-local status
```

- Sloty UTC co 15 minut (:04/:19/:34/:49); brak powtarzania tego samego slotu
  po restarcie i cofnięciu zegara. Pominięte sloty są liczone, nie są odtwarzane
  sztucznymi zapytaniami; silnik źródeł i jego trwałe `next_due_at` nadrabiają
  rzeczywiście należną pracę.
- Dane w `gi_sources.sqlite3`, dziennik slotów i status w `local-runtime.sqlite3`.
  Dziennik utrwalany przed rozpoczęciem pracy, wynik zatwierdzany po pracy.
  `RUNNING` po przerwaniu procesu zostaje `INTERRUPTED`, nie SUCCESS. Nie
  usuwa obcych blokad SQLite; po awarii czeka na ich naturalne wygaśnięcie,
  co może kosztować jeden lub więcej slotów. Blokada flock chroni wyłącznie
  procesy tego nadzorcy; nie jest blokadą dla wszystkich starszych narzędzi.
- SUCCESS, IDLE, PARTIAL, BLOCKED, FAILED, INTERRUPTED i NOT_DUE są rozróżniane.
  `once` powtarzający nieudany slot zachowuje kod błędu. `status` to odczyt
  historii, nie dowód zdrowia aktualnego procesu ani pełnego stanu danych.
- Budżet źródeł i margines do kolejnej granicy czasu są lokalne; nie obiecują
  bezwarunkowej twardej granicy przy zawieszonym systemie operacyjnym.
- Nie tworzy nowej bazy po utracie istniejącej, nie traktuje TEST_FIXTURE jako
  REAL_PUBLIC_SOURCES, nie korzysta z sekretów chmury. Nie instaluje systemd,
  nie uruchamia produkcji, nie publikuje. To część IND-008, nie rozwiązanie
  całego IND-007/009/016/019.
- Odbiór lokalny: syntetyczne odpowiedzi + rzeczywiste SQLite, doba 96 slotów
  w kontrolowanym zegarze, restart i zabicie osobnego procesu także podczas
  trwającej transakcji; brak rzeczywistej 24-godzinnej pracy na serwerze,
  potwierdzenia kosztu utrzymania i migracji produkcyjnej bazy. Nadal
  wymagana decyzja właściciela przed aktywacją.

```sh
python -m unittest discover -s tests -p test_codex_local_runtime.py -v
```

### IND-010 — codzienna dostawa bez Actions, KV i Google Drive (kandydat, Linux)

Ten sam harmonogram może przed każdym kwadransem dostarczyć pakiety redakcyjne zamkniętych wydań do
prywatnego folderu na dysku. Używa tych samych narzędzi co chmura (`Build-CloudGiPackage.py`, `Deliver-GiDrive.py`);
zmieniają się tylko dwa końce: baza z katalogu harmonogramu (`--local-data`) i folder zamiast Drive (`--folder`).

```sh
mkdir -m 700 /private/gi-dostawy      # folder musi istnieć; podaj podfolder dysku, a nie sam punkt montowania
python -m runner.local_runtime --data-dir /private/gi-local --deliver-to /private/gi-dostawy watch
# Jednorazowo, bez harmonogramu (można powtarzać; gotowa dostawa jest tylko potwierdzana):
python tools/gi_local_delivery.py --data-dir /private/gi-local --folder /private/gi-dostawy
```

- Wynik to jeden wiersz na wydanie: `DELIVERED`, `READY` (już gotowe, sumy sprawdzone), `WAITING` (trwa jeszcze przebieg
  zaczęty przed 20:45), `EMPTY` (przez całe okno komputer niczego nie pobrał, więc nie ma czego dostarczyć), `UNFINISHED`
  (dostawę zaczęto z innej bazy i ta nie ma z czego jej dokończyć), `NO_RIGHTS_CATALOG` (zaległe wydanie 13–22 XII bez
  katalogu praw) albo `FAILED`.
- Pakiet powstaje z bazy dokładnie z chwili zamknięcia, bo dostawa rusza przed pierwszym pobraniem po 20:45: wieczorem, a po
  nocy z wyłączonym komputerem rano. Gdy ta próba się nie uda (np. pełny dysk), następna niesie te same wydarzenia i dane, ale
  terminy skreślone przez źródło po zamknięciu i odłożone szczegóły są według nowszej bazy; pakiet to podaje
  (`read_after_cutoff`).
- Okresy bez odczytów są wymienione w pakiecie (`collection_breaks`): komputer nie pobierał danych (`NOT_RUNNING`) albo przez
  godzinę lub dłużej nie odpowiedziało żadne źródło (`NO_ANSWER`, zwykle sieć tego komputera).
- Wydanie pominięte przez dłuższą przerwę jest dostarczane po powrocie, od najstarszego: do miesiąca wstecz, licząc od
  pierwszego kwadransa harmonogramu albo pierwszej dostawy w folderze. Nowy, pusty folder dostaje więc też te zaległe.
  Wydania do archiwum kopiuj, nie przenoś: przeniesione wróci przy następnej dostawie, zbudowane z nowszej bazy.
- Każdy plik jest zapisywany raz, w całości i nigdy zastępowany, a `REDAKCJA_READY.json` powstaje na końcu. Przerwana
  dostawa kończy się przy następnym kwadransie z plików już zapisanych; zmieniony plik jest zgłaszany, nie poprawiany.
- Dwie dostawy uruchomione naraz nie przeszkadzają sobie: druga czeka i potwierdza komplet pierwszej. Blokada działa na
  dysku tego komputera, nie na udziale sieciowym.
- Folder kopiuj w całości, z ukrytymi plikami (trzymają sumy kontrolne). Folder wewnątrz repozytorium jest odrzucany.
- Generacją jest numer kwadransa ostatniego odczytu w bazie; jest większa od generacji chmurowych, a zaległe wydania oddane
  razem mają ten sam numer.
- Zatrzymanie harmonogramu w trakcie dostawy, także przez zamknięcie okna terminala, usuwa jej pliki tymczasowe (prywatną
  kopię bazy); po zaniku zasilania mogą zostać w katalogu tymczasowym systemu.
- Prawa bez zmian: wydania 13–22 XII 2026 wymagają przypiętego katalogu (`--rights-catalog`), rejestr praw
  (`--rights-ledger` z sumą) tylko zawęża dostawę. Projekcja publiczna nie powstaje z bazy lokalnej.
- Odtworzenie bez Drive: `gi_local_handoff.py` kopiuje pokwitowany pakiet na inny nośnik i porównuje bajty,
  `gi_local_projection_input.py` robi to samo z zatwierdzonym wejściem projekcji.
- Odbiór w chmurze: ta sama baza przez KV i z dysku daje identyczny pakiet poza numerem generacji (także na prywatnej
  kopii prawdziwej bazy); przerwania zapisu, 16 pełnych dysków, dwie dostawy naraz, komputer bez sieci, wyłączony na noc i na
  kilka zamknięć. Brak odbioru na komputerze właściciela i naturalnej doby.

### IND-009 — niezależna kopia lokalnej bazy i jej odtworzenie (kandydat, Linux)

```sh
mkdir -m 700 /mnt/drugi-dysk/gi-kopie      # folder musi istnieć, najlepiej na innym dysku niż baza
python -m runner.local_runtime --data-dir /private/gi-local --copies-to /mnt/drugi-dysk/gi-kopie watch
# Stan kopii (każda czytana i sprawdzana od nowa) oraz odtworzenie do nowego albo pustego katalogu:
python -m runner.local_runtime --data-dir /private/gi-local --copies-to /mnt/drugi-dysk/gi-kopie status
python -m runner.local_runtime --data-dir /private/gi-local-2 --copies-to /mnt/drugi-dysk/gi-kopie restore
```

- Kopia powstaje po kwadransie, co 6 godzin (`--copy-hours`, najwyżej 24): baza źródeł i dziennik kwadransów z jednego
  zatwierdzonego stanu. Widoczna staje się dopiero po odczytaniu z dysku, z pominięciem pamięci systemu, i sprawdzeniu sum,
  spójności i kluczy obcych.
- Zostaje 8 kopii (`--copies-keep`, najmniej 2); na dysku potrzebne jest miejsce na jedną więcej. Znika tylko wcześniejszy
  stan tej samej bazy, i to wtedy, gdy dwie najnowsze kopie są dobre. Uszkodzona, która nim nie jest (np. nowsza od tej,
  z której odtworzono) albo której dziennika nie da się sprawdzić, zostaje, a każda nowa kopia wymienia ją w `damaged`
  z kodem 1, dopóki jej nie usuniesz. Nieudana kopia to `FAILED` i kod 1, a pobieranie źródeł trwa dalej. Dysk, który
  przestał odpowiadać i nie zgłasza błędu, zatrzymuje też pobieranie.
- `restore` bierze najnowszą dobrą kopię, wymienia nowsze uszkodzone (`RESTORED_FROM_OLDER_COPY`) i nigdy nie zastępuje
  istniejących danych. Podaj podkatalog dysku, a nie sam punkt montowania. Kwadranse po kopii są potem widoczne jako
  pominięte, a wydarzenia pobrane ponownie po odtworzeniu starszej kopii mogą jeszcze raz trafić do najbliższego wydania.
- Jeden folder należy do jednej bazy. Dobra kopia z inną historią zatrzymuje kopiowanie (`LOCAL_COPY_FOLDER_OF_ANOTHER_STORE`)
  i odtwarzanie (`LOCAL_COPY_FOLDER_OF_SEVERAL_STORES`), a `copies` wymienia jej nazwę. Tak jest też, gdy dwie bazy wyszły
  z jednej kopii: odtworzona na próbę pracuje obok oryginału, harmonogram wrócił na stary katalog po pracy na odtworzonym
  albo najnowszej kopii nie dało się odczytać tylko w chwili odtwarzania. Zdecyduj, która baza jest właściwa; kopie drugiej
  przenieś, a jeśli ma dalej pracować, daj jej osobny folder. `restore` widzi tylko folder: jeśli zapisywała w nim jedna
  z tych baz, oddaje jej stan.
- `same_disk: true` ostrzega, że kopia nie przeżyje awarii dysku.
- Dziennik wyprzedzający zegar (data komputera na chwilę skoczyła) to `CLOCK_INCONSISTENT` i kod 1: do tej daty nic nie jest
  pobierane. Przenieś z folderu kopie z przyszłą datą i odtwórz wcześniejszą do nowego katalogu.
- `status` zwraca 1, gdy któraś kopia jest uszkodzona (`DAMAGED`) albo ma inną historię (`OTHER_STORE`, kopiowanie stoi), gdy
  dziennika bazy nie da się odczytać (`STORE_UNREADABLE` przy dobrych kopiach: nowe nie powstają) oraz gdy brakuje bazy lub
  folderu, i pokazuje to, co zostało.
- Zapisuje jeden proces naraz: blokada katalogu danych obejmuje kwadrans i kopię.
- Odbiór w chmurze: zabicie procesu na każdej linii kopiowania i odtwarzania, wyścig sześciu procesów, zapis w trakcie
  kopiowania, dysk po cichu zapisujący inne bajty, dwie bazy z jednej kopii w jednym folderze, dziewięć za małych dysków
  z prawdziwą bazą 85 MB (kopia ok. 1 s). Produkcyjny magazyn chmurowy bez zmian.

### GI-015 / GI-016 — niezmienne generacje bazy w chmurze (przygotowane, wyłączone)

- Zmienna repozytorium `GI_DB_LAYOUT=xz-gen` zapisuje każdą generację pod własną nazwą, której nic nie nadpisuje. Meta
  wskazuje nową dopiero wtedy, gdy cały zapis da się odczytać z powrotem, i wymienia trzy: bieżącą, poprzednią i trzecią,
  ostatnią z wcześniejszej doby UTC. Bez tej zmiany zmiennej układ A/B działa bajt w bajt jak dotąd.
- Generację, która wypadła z mety, usuwa dopiero następny cykl. Zapis przerwany przed metą zostaje w spisie
  `gi/db/g/pending.json` i znika, gdy ma ponad godzinę.
- Potrzebna jest bramka, która nazwy `gi/db/g/…` przyjmuje, oddaje i usuwa (`DELETE` z odpowiedzią 204). Przy każdej jej
  odmowie cykl zapisuje w A/B i ostrzega, więc zbyt wczesne włączenie niczego nie psuje. Odpowiedzi 429 i 5xx to awaria, jak
  przy każdym innym kluczu.
- Dwaj piszący naraz nie niszczą sobie danych, bo nie dzielą żadnej nazwy. Wyłączności piszącego klient sam nie zapewni: bramka
  sprawdza numer generacji odczytem przed zapisem. Praca jednego może więc przepaść, i to także przy `meta_visible: true`.
  Temu zapobiegnie dopiero magazyn z atomowym warunkiem.
- W pierwszej dobie po włączeniu trzecia wersja leży jeszcze w slocie A/B, więc przerwany zapis zastępczy może ją zepsuć.
  Cykl tego nie zgłasza, pokazuje to `check-all`. Bieżąca i poprzednia są całe.
- Doba 112 cykli po trzy części to 562 zapisy, 336 usunięć i 1349 odczytów (A/B: 450, 0 i 674) przy darmowych 1000, 1000
  i 100 000. W magazynie leży najwyżej pięć generacji, dwa sloty A/B i resztki przerwanych zapisów z ostatniej godziny. Ponad
  500 MiB generacji cykl nie zapisze, więc razem to najwyżej ok. 650 MB z darmowego 1 GB.
- Odbiór na magazynie syntetycznym: proces przerwany po każdej zmianie w magazynie, dwaj piszący w każdym miejscu cyklu,
  opóźniona widoczność, uszkodzone części, odmowy bramki, doba z licznikiem operacji, przejście A/B → generacje → A/B przy
  dawnym czytelniku i odtworzenie trzeciej, gdy dwie nowsze są zepsute. Produkcyjny magazyn chmurowy bez zmian.

#### Baza z chmury: sprawdzenie, kopia na dysk i odtworzenie

Punkty 1–4 niczego w chmurze nie zmieniają i działają także dziś, w układzie A/B: jest w nim bieżąca i poprzednia wersja, bez
trzeciej. Polecenia wpisuj w katalogu repozytorium, na Windows z `.venv\Scripts\python` zamiast `python`. Potrzebny jest adres
i hasło bramki magazynu, te same co w sekretach `GI_STORE_URL` i `GI_STORE_TOKEN`. Nie ma ich w repozytorium, a GitHub zapisanego
sekretu już nie pokaże.

1. Podaj adres i hasło. Znikną razem z oknem. Na Linuksie: `read -r GI_STORE_URL; read -rs GI_STORE_TOKEN; export GI_STORE_URL
   GI_STORE_TOKEN`.

   ```powershell
   $env:GI_STORE_URL = Read-Host "Adres bramki"
   $env:GI_STORE_TOKEN = Read-Host "Hasło bramki"
   ```

2. Sprawdź wszystkie wersje:

   ```sh
   python -m runner.dbstore check-all
   ```

   `current` to bieżąca, `prev` poprzednia, `third` trzecia. `"ok": true` znaczy, że zgadzają się sumy, schemat i integralność
   bazy. Przy `false` obok jest powód, a polecenie kończy się kodem 1. W układzie A/B cykl w toku nadpisuje poprzednią, więc jej
   `false` sprawdź jeszcze raz po kilku minutach.

3. Zapisz dobre wersje do plików. To cała baza, więc folder ma być prywatny i poza repozytorium, najlepiej na innym dysku:

   ```sh
   mkdir "$HOME/gi-chmura"
   python -m runner.dbstore export current "$HOME/gi-chmura/current.xz"
   python -m runner.dbstore export prev "$HOME/gi-chmura/prev.xz"
   python -m runner.dbstore export third "$HOME/gi-chmura/third.xz"
   ```

   Każda jest przed zapisem sprawdzana, a istniejący plik nie jest zastępowany. Bez trzeciej wersji ostatnie polecenie odpowie
   „meta nie wymienia trzeciej generacji”. Nazwa z końcówką `.sqlite3` daje zwykłą bazę, `.xz` i `.gz` spakowaną.

4. Wypróbuj plik poza chmurą. Otwórz do tego drugie okno i nie podawaj w nim adresu ani hasła. Na Linuksie:
   `export KV_MOCK_DIR="$HOME/gi-chmura/proba"`.

   ```powershell
   $env:KV_MOCK_DIR = "$HOME/gi-chmura/proba"
   ```

   ```sh
   python -m runner.dbstore restore-file "$HOME/gi-chmura/prev.xz" --empty-store --apply
   python -m runner.dbstore check-all
   ```

   Drugie polecenie ma pokazać `"ok": true`. Zamknij to okno: dopóki istnieje zmienna `KV_MOCK_DIR`, polecenia dotyczą folderu
   próby, a nie chmury. Folder próby można usunąć.

5. Odtwórz bazę w chmurze, gdy punkt 2 pokazał, że bieżąca jest zła, albo gdy ma złe dane mimo dobrych sum. Najpierw próba bez
   zapisu; przykład dotyczy trzeciej wersji:

   ```sh
   python -m runner.dbstore restore-third
   ```

   | Co jest dobre | Polecenie |
   |---|---|
   | poprzednia | `restore-prev` |
   | tylko trzecia | `restore-third` |
   | tylko plik z punktu 3 | `restore-file "$HOME/gi-chmura/prev.xz"` |

   Wynik podaje `continuity_floor`, czyli koniec okna ostatniego wydania. Zatrzymaj cykl i powtórz polecenie z tą wartością
   po `--not-before` (gdy pole jest puste, wpisz koniec okna ostatniego dostarczonego wydania). `gh` musi być zalogowany,
   a na Linuksie zamiast drugiego polecenia jest `export GI_CYCLE_PAUSED=1`:

   ```sh
   gh workflow disable gi.yml
   ```

   ```powershell
   $env:GI_CYCLE_PAUSED = "1"
   ```

   ```sh
   python -m runner.dbstore restore-third --not-before 2026-12-05T19:45:00Z --apply
   python -m runner.dbstore check-all
   ```

   Gdy ostatni cykl jeszcze pracuje, polecenie odmówi: powtórz je po kilku minutach. Odmówi też, gdy dane są starsze niż ostatnie
   wydanie (`older_than_not_before`), bo jego wydarzenia wróciłyby jako nowe. Możesz się na to świadomie zgodzić: wpisz
   `--allow-older` zamiast `--not-before` z datą. Gdy `check-all` pokazuje już dobrą bieżącą, odczekaj kilka minut, bo magazyn
   pokazuje zmiany z opóźnieniem, i wznów cykl:

   ```sh
   gh workflow enable gi.yml
   ```

   Wycofana wersja zostaje jako poprzednia, więc odtworzenie cofa się tak samo, poleceniem `restore-prev`.

6. Gdy magazyn w chmurze jest całkiem pusty, zrób to samo co w punkcie 5 z poleceniem `restore-file` i dopisanym `--empty-store`.
   Nowa meta nie zna wtedy końca ostatniego wydania, więc pakiety dnia nie powstaną, dopóki raz go nie podasz. Po 20:45, przy
   zatrzymanym cyklu, uruchom w tym samym oknie jeden cykl na komputerze i dopiero potem wznów `gi.yml`:

   ```powershell
   $env:GI_CYCLE_LOCAL_WRITER = "1"
   $env:GI_DB_LAYOUT = "xz-ab"
   $env:GI_BRIEF_SINCE = "2026-12-05T19:45:00Z"
   ```

   ```sh
   python -m runner.cycle
   ```

   Robocza kopia bazy zostaje potem w folderze `gi-runner-data` w katalogu tymczasowym systemu. Usuń ją.

7. Gdy zginęła sama meta („brak gi/meta.json”), części bazy nadal leżą w magazynie. Ich nazwy podaje ostatni udany cykl
   (`generations.slots`), a w układzie A/B to `A` i `B`. To polecenie składa jedną wersję w plik, który trzeba wypróbować jak
   w punkcie 4:

   ```sh
   python -c "import sys, itertools, pathlib; from runner.kv import KV; kv = KV.from_env(); pathlib.Path(sys.argv[2]).write_bytes(b''.join(itertools.takewhile(bool, (kv.get(f'gi/db/{sys.argv[1]}/{i}.xz') for i in itertools.count()))))" A "$HOME/gi-chmura/bez-mety.xz"
   ```

   Samo odtworzenie w chmurze wtedy odmówi, także z `--empty-store`, bo widzi ślady bazy. Usunięcie ich w panelu Cloudflare
   (`gi/db/A/0.xz`, `gi/db/B/0.xz`, `gi/db.sqlite3.gz`, `gi/db.prev.sqlite3.gz`, `gi/db/g/pending.json`) to osobna decyzja
   właściciela, nie wcześniej niż po udanej próbie pliku.

#### Generacje: kolejność włączenia i powrót do A/B

1. Zrób punkty 1–4 z poprzedniego rozdziału: obie wersje dobre, pliki na dysku.
2. Najpierw zmień bramkę, żeby przyjmowała nazwy `gi/db/g/…`. Układ A/B jej nie używa, więc cykl ma dalej kończyć się sukcesem.
3. Włącz: `gh variable set GI_DB_LAYOUT --body xz-gen` (albo na GitHubie: Settings, Secrets and variables, Actions, Variables).
4. W podsumowaniu następnego cyklu ma być `"layout": "xz-gen"` i `"meta_visible": true`. Pole `generations_hold` znaczy, że
   bramka odmówiła: baza jest zapisana w A/B, a pole podaje powód.
5. Po trzech cyklach `check-all` ma pokazać trzy dobre wersje, bieżącą i poprzednią ze slotem `g/…`, a niedługo po
   najbliższej północy UTC także trzecią.

Powrót to `gh variable set GI_DB_LAYOUT --body xz-ab`. Najbliższy cykl zapisuje najnowszą bazę w A/B, a trzeci zwykle zostawia sam
ten układ. Bramkę albo kod wolno cofnąć dopiero, gdy udany cykl nie ma już w podsumowaniu pola `generations`, a `check-all`
pokazuje `"layout": "xz-ab"` i tylko sloty `A` i `B`. Wcześniej dawny kod nie przeczyta nowych nazw (kod 3), a dawna bramka ich nie
odda, więc cykl niczego nie zapisze, dopóki nie wrócą. Nieudany cykl też nie ma tego pola i niczego nie dowodzi. Gdy pierwszy
cykl po włączeniu zginie przed zapisem mety i układ od razu zostanie wyłączony, pole się nie pojawi, a części tej próby usunie
dopiero następne włączenie.

Czego nie robić:

- Nie cofaj bramki ani kodu przed końcem powrotu i nie włączaj układu, zanim bramka jest zmieniona.
- Nie używaj `--apply`, gdy cykl pracuje, ani dwóch odtworzeń naraz. `GI_CYCLE_PAUSED=1` tylko potwierdza, że cykl stoi, a zatrzymuje
  go `gh workflow disable gi.yml`.
- Nie zmieniaj `GI_DB_LAYOUT` w trakcie odtwarzania.
- Nie usuwaj ręcznie `gi/meta.json`, `gi/db/g/pending.json` ani części bazy. Zbędne generacje usuwa sam cykl.
- Nie uruchamiaj `python -m runner.cycle` z adresem bramki inaczej niż w punkcie 6: bez `GI_DB_LAYOUT` program zapisałby bazę
  w dawnym układzie gzip.
- Nie wpisuj adresu ani hasła bramki do plików, zgłoszeń i rozmów, a plików z bazą nie kładź w repozytorium, bo jest publiczne.

### Rejestr praw źródeł (R39, `sd-source-rights-ledger/1`, kandydat)

`tools/gi_source_rights.py` prowadzi ewidencję warunków i decyzji dla każdego źródła jako dopisywany łańcuch zdarzeń JSONL. Każde zdarzenie jest zapisane kanonicznie i wskazuje SHA-256 poprzedniego wiersza. Nowa wersja rejestru musi bajt w bajt zawierać poprzednią (`check --previous`), więc historii decyzji, dowodów i zmian warunków nie da się usunąć ani przepisać. Dane rejestru leżą prywatnie, obok katalogu praw. To repozytorium zawiera tylko kod i dane syntetyczne w testach.

**Cztery klasy użycia** (kanały katalogu `sd-ecosystem-rights/1`):

| Klasa | Kanały katalogu |
|---|---|
| zbieranie | `automatic_fetch`, `storage`, `history` |
| prywatne użycie | `processing`, `combining`, `derived_analysis` |
| opracowanie redakcyjne | `editorial_use` |
| publikacja publiczna | `public_display`, `redistribution`, `customer_export`, `paid_gi_use` |

**Rodzaje zdarzeń:**
- `TERMS_OBSERVED` — warunki wydawcy z adresem, sumą, datą i oceną. Suma `null` oznacza jawny brak dowodu.
- `TERMS_VERIFIED` — rodzaj licencji; bezterminowa albo z datą końca.
- `PERMISSION` — decyzja o jednym użyciu z podstawą `CATALOG_IN_FORCE`, `VERIFIED_TERMS` albo `OWNER_DECISION`.
- `REVOCATION` — odwołanie decyzji.

**Reguły (silnik ich pilnuje, nie tworzy praw):**
- Opracowanie redakcyjne i publikacja są dozwolone wyłącznie jawną decyzją właściciela (`OWNER_DECISION`), opartą na warunkach z dowodem.
- Zweryfikowana licencja bezterminowa nie dostaje daty końca. Sztuczny termin jest błędem. Licencja terminowa ogranicza zgodę.
- Wygaśnięcie, odwołanie albo zmiana warunków blokuje tylko użycie, którego dotyczy. Zmienione warunki blokują użycie zewnętrzne. Prywatne trwa z alarmem do przeglądu.
- `watch` wykrywa zgody wygasające w horyzoncie (domyślnie 14 dni), zgody wygasłe, zmienione warunki, brak dowodu i warunki niezweryfikowane.

**Dostawa prywatna:**
- `Build-CloudGiPackage.py --rights-ledger PLIK --rights-ledger-sha256 SUMA` tylko zawęża dostawę do źródeł ze zgodą na zbieranie i prywatne użycie w dniu wydania. Nigdy nie poszerza dotychczasowego filtra.
- W `GI_PAKIET.json/md` dopisuje stan klas użycia i alarmy; samokontrola sprawdza, czy alarmy są w Markdownie.
- Bez rejestru pakiet jest dokładnie taki jak dotąd.

**Przygotowanie rejestru:**
- `bootstrap` tworzy pierwszą wersję z przypiętego katalogu. Zawiera obserwacje warunków i stan obowiązujący dla zbierania i prywatnego użycia; żadnych zgód redakcyjnych ani publicznych, żadnych weryfikacji.
- Przypięcie rejestru w produkcyjnej dostawie należy do właściciela.

```
python tools/gi_source_rights.py bootstrap --catalog KATALOG_PRAW.json --catalog-sha256 SUMA --at 2026-12-21T00:00:00Z --actor ktoś > REJESTR.jsonl
python tools/gi_source_rights.py check --ledger REJESTR.jsonl --sha256 SUMA [--previous POPRZEDNI.jsonl]
python tools/gi_source_rights.py watch --ledger REJESTR.jsonl --sha256 SUMA --date 2026-12-23   # kod 1 tylko przy błędach
```
