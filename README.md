# gi-runner

Zbieranie publicznych źródeł GI (Świat Dzisiaj) co 15 minut w GitHub Actions, bez komputera właściciela.
Repozytorium zawiera wyłącznie kod `gi_sources` i workflow — bez danych i bez sekretów. Baza między cyklami leży w Workers KV właściciela, dostępnej wyłącznie przez pośrednika z jednym wiązaniem do tej przestrzeni (sekret repozytorium, bez tokenu Cloudflare). Logi zawierają tylko liczby i statusy. Licencja: wszelkie prawa zastrzeżone (brak pliku LICENSE).

### Prywatny dziennik GI (GI-067, kandydat)

Domyślny eksport i API pozostają w formacie `sd-audit/1`. Odbiorcy z włączoną obsługą v2 mogą jawnie wybrać `audit-export --schema sd-audit/2 --out <prywatny-plik>` albo parametr `schema=sd-audit/2` w prywatnym API audytu. V2 podaje dokładną liczbę ponowień albo `UNKNOWN` i nie jest kontraktem publicznej projekcji. Wcześniejsze ID zdarzeń zachowują się tak samo: nie wolno podmieniać v1 przez v2 pod tym samym ID. Nie włączać v2 w istniejącym importerze przed odebraniem kompatybilnego odbiorcy.

### IND-008 — lokalny harmonogram GI (kandydat, Linux i Windows)

Istniejący silnik `gi_sources` może pracować na własnym trwałym pliku SQLite bez
GitHub Actions, Workers KV, Drive ani Sites. Nadzorca `runner.local_runtime`
korzysta z tego samego rejestru źródeł, parserów, budżetów, statusów, audytu i
mechanizmu należnych źródeł; nie implementuje drugiego kolektora.

**Nie uruchamiać na katalogu używanym przez produkcyjny cykl, `gi_sources serve`
lub inne procesy zapisujące.** Dopiero po autoryzowanym odbiorze operator zakłada
osobny prywatny katalog na trwałym dysku tego komputera (Linux: własność użytkownika,
chmod 700; Windows: dostęp tylko dla użytkownika, SYSTEM i administratorów).
Przykłady administracyjne, nie polecenie uruchomienia produkcji (te same polecenia
działają na Windows, zob. niżej):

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
  co może kosztować jeden lub więcej slotów. Blokada pliku (flock, na Windows
  blokada bajtu) znika razem z procesem i chroni wyłącznie procesy tego nadzorcy;
  nie jest blokadą dla wszystkich starszych narzędzi.
- SUCCESS, IDLE, PARTIAL, BLOCKED, FAILED, INTERRUPTED i NOT_DUE są rozróżniane.
  `once` powtarzający nieudany slot zachowuje kod błędu. `status` to odczyt
  historii, nie dowód zdrowia aktualnego procesu ani pełnego stanu danych.
- `status` podaje ostatnie kwadranse (`slots`) i wykaz przerw z ostatniego miesiąca
  (`breaks`), także trwającej: `NOT_RUNNING` to kwadranse, które się nie odbyły
  (komputer uśpiony albo wyłączony, przebieg przerwany), `NO_ANSWER` to godzina lub
  dłużej bez odpowiedzi żadnego źródła. Po przerwie należne źródła są pobierane raz.
- Budżet źródeł i margines do kolejnej granicy czasu są lokalne; nie obiecują
  bezwarunkowej twardej granicy przy zawieszonym systemie operacyjnym.
- Nie tworzy nowej bazy po utracie istniejącej, nie traktuje TEST_FIXTURE jako
  REAL_PUBLIC_SOURCES, nie korzysta z sekretów chmury. Nie instaluje systemd ani
  zadania Windows, nie uruchamia produkcji, nie publikuje. To część IND-008, nie rozwiązanie
  całego IND-007/009/016/019.
- Odbiór lokalny: syntetyczne odpowiedzi + rzeczywiste SQLite, doba 96 slotów
  w kontrolowanym zegarze, restart i zabicie osobnego procesu także podczas
  trwającej transakcji; brak rzeczywistej 24-godzinnej pracy na serwerze,
  potwierdzenia kosztu utrzymania i migracji produkcyjnej bazy. Nadal
  wymagana decyzja właściciela przed aktywacją.

```sh
python -m unittest discover -s tests -p test_codex_local_runtime.py -v
```

#### Windows 11: start po zalogowaniu i praca w tle

Wszystko wykonuj jako ten sam zwykły użytkownik, w zwykłym oknie PowerShell. Nie „Uruchom jako administrator”: plików
założonych przez administratora zwykły użytkownik potem nie otworzy. Katalog danych ma leżeć na dysku NTFS tego komputera, poza
repozytorium i poza OneDrive (OneDrive zwykle obejmuje Pulpit, Dokumenty i Obrazy). Ścieżki podawaj bez `\` na końcu.

Raz pobierz i zainstaluj program (Git z git-scm.com, Python 3.13 z python.org). Bez Gita: na stronie repozytorium „Code”, „Download
ZIP”, a rozpakuj tak, żeby `README.md` leżał w `gi\gi-runner`. Dalsze polecenia wpisuj w tym katalogu. Folder kopii wybierz najlepiej na
innym dysku. Katalogu danych nie zakładaj ręcznie: `--initialize` robi to sam, od razu prywatnie. Ostatnie polecenie pobiera już należne
źródła:

```powershell
git clone https://github.com/oskarorzechowskihub/gi-runner.git "$HOME\gi\gi-runner"
cd "$HOME\gi\gi-runner"
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
mkdir -Force "E:\gi-kopie"
.venv\Scripts\python -m runner.local_runtime --data-dir "$HOME\gi\dane" --initialize once
```

Zadanie w Harmonogramie zadań Windows: popraw trzy ścieżki w pierwszym wierszu i wklej całość. Narzędzie samo niczego w systemie nie
rejestruje.

```powershell
$repo, $dane, $kopie = "$HOME\gi\gi-runner", "$HOME\gi\dane", "E:\gi-kopie" | ForEach-Object { $_.TrimEnd("\") }
$polecenie = New-ScheduledTaskAction -Execute "$repo\.venv\Scripts\pythonw.exe" -WorkingDirectory $repo `
    -Argument "-m runner.local_runtime --data-dir `"$dane`" --copies-to `"$kopie`" watch"
$start = @(
    New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 15)
)
$ustawienia = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "GI harmonogram" -Force -Action $polecenie -Trigger $start -Settings $ustawienia
```

- Harmonogram rusza po zalogowaniu i pracuje bez okna (`pythonw.exe`). Co 15 minut Windows sprawdza, czy działa, i uruchamia go tylko
  wtedy, gdy nie działa (`IgnoreNew`), więc wstaje też po błędzie. `StartWhenAvailable` to „uruchom zadanie jak najszybciej po
  pominięciu zaplanowanego uruchomienia” (komputer był wyłączony), a zerowy limit czasu wyłącza domyślne zatrzymanie po trzech
  dniach. Katalog roboczy musi być katalogiem repozytorium. Zadanie nie budzi uśpionego komputera. Gdyby Windows odmówił rejestracji
  (odmowa dostępu), usuń wiersz z `-AtLogOn`: zadanie ruszy wtedy najwyżej 15 minut po zalogowaniu.
- Codzienną dostawę (niżej, IND-010) włącza dopisane do argumentów `` --deliver-to `"D:\gi-dostawy`" `` (folder musi istnieć:
  `mkdir -Force "D:\gi-dostawy"`).
- Zmiana ustawień: popraw wiersz i wklej całość jeszcze raz (`-Force` zastępuje poprzednie zadanie), a potem
  `Stop-ScheduledTask "GI harmonogram"` i `Start-ScheduledTask "GI harmonogram"`.
- Stan: `(Get-ScheduledTask "GI harmonogram").State` (`Running` = pracuje) oraz `status`, który można uruchomić zawsze:

  ```powershell
  .venv\Scripts\python -m runner.local_runtime --data-dir "$HOME\gi\dane" --copies-to "E:\gi-kopie" status
  ```

  Harmonogram bez okna nie ma gdzie wypisać wyników, więc `status` pokazuje w `last` ostatni wynik kopii i dostawy, a w `newest_copy`
  wiek najnowszej dobrej kopii (opis w IND-009).
- Zatrzymanie: `Disable-ScheduledTask "GI harmonogram"`, a potem `Stop-ScheduledTask "GI harmonogram"`; samo `Stop-ScheduledTask`
  zatrzymuje go najwyżej na 15 minut. Wznowienie: `Enable-ScheduledTask` i `Start-ScheduledTask`, usunięcie:
  `Unregister-ScheduledTask`, każde z tą samą nazwą. Danych te polecenia nie ruszają.
- Zakończenie zadania, wylogowanie i zamknięcie okna terminala zabijają proces od razu, jak zanik zasilania: niedokończona
  transakcja znika, kwadrans ma stan `INTERRUPTED`, a jeśli trwało pobieranie, następny kwadrans lub dwa mogą być `BLOCKED`. Danych
  to nie uszkadza. Tylko Ctrl+C w oknie terminala zatrzymuje harmonogram łagodnie.
- Gdy zadanie od razu się kończy (`Get-ScheduledTaskInfo "GI harmonogram"`, `LastTaskResult` 1), wpisz w katalogu repozytorium to samo
  polecenie z `python.exe` zamiast `pythonw.exe`: powód pojawi się w oknie. `LOCAL_RUNTIME_ALREADY_RUNNING` znaczy, że drugi
  harmonogram pracuje już na tych danych.
- `LOCAL_RUNTIME_DIRECTORY_NOT_PRIVATE`: katalog albo jedna z baz należy do kogoś innego lub lista dostępu wpuszcza kogoś poza Tobą,
  SYSTEM i administratorami (np. katalog założony ręcznie na innym dysku albo baza przeniesiona z udostępnionego folderu).
  `LOCAL_RUNTIME_NO_ACCESS`: pliki założyło inne konto albo administrator. Naprawa jest ta sama: krok 2 z „Nowy komputer albo Windows
  od nowa” (koniec IND-009), z katalogiem danych w pierwszym wierszu.
- `privacy` w `status` mówi, co z prywatności katalogu sprawdzono, a czego zwykły program nie sprawdzi (`not_checked`): czy OneDrive
  albo inny program nie wysyła go do chmury i czy dysk jest szyfrowany (BitLocker).
- Testy na Windows uruchamia zadanie `windows` w `.github/workflows/gi-drive-tests.yml` (pull request). Brak odbioru na komputerze
  właściciela i naturalnej doby.

### IND-010 — codzienna dostawa bez Actions, KV i Google Drive (kandydat, Linux i Windows)

Ten sam harmonogram może przed każdym kwadransem dostarczyć pakiety redakcyjne zamkniętych wydań do
prywatnego folderu na dysku. Używa tych samych narzędzi co chmura (`Build-CloudGiPackage.py`, `Deliver-GiDrive.py`);
zmieniają się tylko dwa końce: baza z katalogu harmonogramu (`--local-data`) i folder zamiast Drive (`--folder`).

```sh
mkdir -m 700 /private/gi-dostawy      # Windows: mkdir -Force "D:\gi-dostawy"; podaj podfolder dysku, a nie sam punkt montowania
python -m runner.local_runtime --data-dir /private/gi-local --deliver-to /private/gi-dostawy watch
# Jednorazowo, bez harmonogramu (można powtarzać; gotowa dostawa jest tylko potwierdzana):
python tools/gi_local_delivery.py --data-dir /private/gi-local --folder /private/gi-dostawy
```

- Wynik to jeden wiersz na wydanie: `DELIVERED`, `READY` (już gotowe, sumy sprawdzone), `WAITING` (trwa jeszcze przebieg
  zaczęty przed 20:45), `EMPTY` (przez całe okno komputer niczego nie pobrał, więc nie ma czego dostarczyć), `UNFINISHED`
  (dostawę zaczęto z innej bazy i ta nie ma z czego jej dokończyć), `RESTORE_UNCONFIRMED` (bazę odtworzono z kopii sprzed
  zamknięcia wydania, więc nie wiadomo, czy ma wszystkie odczyty; wydanie potwierdzi jego oryginalny folder z Twojej kopii,
  przywrócony w całości), `NO_RIGHTS_CATALOG` (zaległe wydanie 13–22 XII bez katalogu praw) albo `FAILED`. Wcześniejszych wydań,
  z których w tej bazie nie ma żadnego odczytu, nie wymienia. Wydania, których foldery założyło inne konto (np. na poprzednim
  komputerze), wymienia razem ostatni wiersz, `NO_ACCESS`: nie wiadomo, czy są gotowe, a nowe powstają dalej. Ostatnie wiersze
  pokazuje też `status`, w `last`.
- Dostarczone wcześniej wydanie, którego folderu nie ma już w całości, jest zgłaszane w każdym przebiegu (kod 3), dopóki folder
  nie wróci z Twojej kopii: `ARCHIVE_MISSING` (brak folderu albo pokwitowania; `attested_by` to wydanie, które porównano z nim
  przy dostawie) albo `ARCHIVE_DAMAGED` (brakuje pliku albo treść, manifest, pokwitowanie i data folderu się nie zgadzają; nic nie
  jest poprawiane). Dotyczy też wydań przeniesionych gdzie indziej. Wydanie zbudowane od nowa w miejsce zaginionego ma w pakiecie `replaces_lost_delivery` i w MD uwagę, że nie jest
  dostarczonym oryginałem. Nie wykrywa utraty najnowszych wydań, z którymi nie porównano jeszcze żadnego późniejszego.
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
  dysku tego komputera, nie na udziale sieciowym; na Windows jest nią plik `.sd_lock` w folderze dostaw.
- Folder kopiuj w całości, z ukrytymi plikami (trzymają sumy kontrolne). Folder wewnątrz repozytorium jest odrzucany.
- Generacją jest numer kwadransa ostatniego odczytu w bazie; jest większa od generacji chmurowych, a zaległe wydania oddane
  razem mają ten sam numer.
- Zatrzymanie harmonogramu w trakcie dostawy, także przez zamknięcie okna terminala, usuwa jej pliki tymczasowe (prywatną
  kopię bazy); po zaniku zasilania mogą zostać w katalogu tymczasowym systemu. Na Windows usuwa je tylko Ctrl+C w oknie
  terminala, a zakończenie zadania i zamknięcie okna działają jak zanik zasilania.
- Prawa bez zmian: wydania 13–22 XII 2026 wymagają przypiętego katalogu (`--rights-catalog`), rejestr praw
  (`--rights-ledger` z sumą) tylko zawęża dostawę. Projekcja publiczna nie powstaje z bazy lokalnej.
- Odtworzenie bez Drive: `gi_local_handoff.py` kopiuje pokwitowany pakiet na inny nośnik i porównuje bajty,
  `gi_local_projection_input.py` robi to samo z zatwierdzonym wejściem projekcji.
- Odbiór w chmurze: ta sama baza przez KV i z dysku daje identyczny pakiet poza numerem generacji (także na prywatnej
  kopii prawdziwej bazy); przerwania zapisu, 16 pełnych dysków, dwie dostawy naraz, komputer bez sieci, wyłączony na noc i na
  kilka zamknięć. Brak odbioru na komputerze właściciela i naturalnej doby.

### IND-009 — niezależna kopia lokalnej bazy i jej odtworzenie (kandydat, Linux i Windows)

```sh
mkdir -m 700 /mnt/drugi-dysk/gi-kopie      # Windows: mkdir -Force "E:\gi-kopie"; najlepiej na innym dysku niż baza
python -m runner.local_runtime --data-dir /private/gi-local --copies-to /mnt/drugi-dysk/gi-kopie watch
# Stan kopii (każda czytana i sprawdzana od nowa) oraz odtworzenie do nowego albo pustego katalogu:
python -m runner.local_runtime --data-dir /private/gi-local --copies-to /mnt/drugi-dysk/gi-kopie status
python -m runner.local_runtime --data-dir /private/gi-local-2 --copies-to /mnt/drugi-dysk/gi-kopie restore
```

- Kopia powstaje po kwadransie, co 6 godzin (`--copy-hours`, najwyżej 24): baza źródeł i dziennik kwadransów z jednego
  zatwierdzonego stanu. Widoczna staje się dopiero po odczytaniu z dysku, z pominięciem pamięci systemu, i sprawdzeniu sum,
  spójności i kluczy obcych.
- Zostaje 8 kopii (`--copies-keep`, najmniej 2); na dysku potrzebne jest miejsce na dwie więcej. Znika tylko wcześniejszy
  stan tej samej bazy, i to wtedy, gdy dwie najnowsze kopie są dobre i ten program je otworzy;
  do tego czasu kopii może być więcej. Stara kopia, której system nie pozwala usunąć (np. jest
  otwarta w innym programie), zostaje do następnego razu: nowe powstają dalej, a wynik wymienia ją w `not_removed` z kodem 1.
  Gdy ta sama nazwa wraca po każdej kopii, prawdopodobnie założyło ją inne konto: nadaj sobie prawa do folderu kopii (niżej:
  „Nowy komputer albo Windows od nowa”, krok 2). Program usuwa tylko własne pliki: kopia albo jej niedokończony katalog (`.czesc`),
  w którym leży coś jeszcze, też zostaje i jest w `not_removed`; zabierz stamtąd swój plik albo oznacz kopię jako zachowaną (niżej). Folder, którego system nie oddaje, daje `LOCAL_COPY_FOLDER_UNREADABLE` i niczego nie rusza.
- Ważną kopię zachowasz na stałe, zakładając w jej katalogu pusty plik `ZACHOWAJ` (w Eksploratorze Windows: nowy dokument tekstowy o tej
  nazwie). Nie znika wtedy nigdy i nie liczy się do ośmiu, `status` wymienia ją w `kept_copies`, a jej uszkodzenie jest zgłaszane przy każdej
  następnej kopii. Usunięcie pliku cofa ochronę.
- Uszkodzona kopia, która nie jest wcześniejszym stanem tej bazy (np. nowsza od tej, z której odtworzono) albo której dziennika
  nie da się sprawdzić, nie znika sama: każda nowa kopia wymienia ją w `damaged` z kodem 1. `DAMAGED` ma też dobra kopia, której
  katalogowi ktoś zmienił datę w nazwie: prawidłową podaje `slot` w jej `KOPIA.json` (sekundy UTC), a po przywróceniu nazwy znów jest
  `OK`. Dopóki jest nowsza od pozostałych, `restore` odmawia (`LOCAL_COPY_NAME_DATE`) i podaje właściwą nazwę. Każdą inną usuń dopiero,
  gdy `status` mówi przy niej `DAMAGED`, a przy nowszej `OK`. `NO_ACCESS` to nie uszkodzenie, tylko brak prawa odczytu (niżej: „Nowy
  komputer albo Windows od nowa”), i takiej kopii nie usuwaj: może być dobra i jedyna.
- Kopia, której bajtów system nie oddaje (zły sektor, zerwany udział sieciowy), mogłaby być dobrą kopią innej bazy, więc nowa nie powstaje
  obok niej: `LOCAL_COPY_UNREADABLE` z nazwą w `copies`, a następny kwadrans próbuje od nowa. Jeśli to się powtarza, podłącz dysk
  ponownie, a gdy to nie pomaga, zabierz tę kopię z folderu. Własne kopie nie zatrzymują pracy, choćby kilka naraz przestało się czytać:
  dziennik bazy pamięta wszystkie, które zapisała albo rozpoznała w tym folderze, oraz pominięte przez `restore`. Nieczytelną wymienia
  w `damaged` każda następna zapisana. Po zmianie ścieżki folderu (np. innej literze dysku) dziennik poznaje je od nowa, więc gdy
  najnowsza akurat wtedy się nie czyta, trzeba ją zabrać. Starsza od czytelnej kopii tej bazy nie zatrzymuje nigdy.
- Nieudana kopia to `FAILED` i kod 1, a pobieranie źródeł trwa dalej. Dysk, który przestał odpowiadać i nie zgłasza błędu,
  zatrzymuje też pobieranie.
- Program porównuje cały schemat bazy (tabele, kolumny, indeksy, wyzwalacze), a nie tylko numer jego wersji. Kopia, której by nie otworzył,
  daje `LOCAL_COPY_SCHEMA_UNSUPPORTED` z powodem i niczego nie zastępuje; starsza jej po cichu nie wyręcza. `status` pokazuje to
  wcześniej: `SCHEMA_UNSUPPORTED` przy kopii, a gdy dotyczy najnowszej, także w `newest_copy` i kodem 1. Bazy bez pełnego schematu
  harmonogram nie przejmuje i na niej nie pracuje (`LOCAL_RUNTIME_SOURCE_SCHEMA`).
- `restore` bierze najnowszą dobrą kopię, wymienia nowsze uszkodzone (`RESTORED_FROM_OLDER_COPY`) i nigdy nie zastępuje
  istniejących danych. Podaj podkatalog dysku, a nie sam punkt montowania. Gdy brakuje miejsca (`LOCAL_RUNTIME_DISK_FULL`),
  nic nie zostawia: zwolnij tyle, ile zajmuje kopia, i powtórz. Kwadranse po kopii są potem widoczne jako
  pominięte. Wydanie, w którego oknie było odtworzenie, zostaje niepotwierdzone (`RESTORE_UNCONFIRMED`): nie wiadomo, co pierwotny
  komputer pobrał po kopii. To, co odtworzony pobrał przed zamknięciem tego wydania, jest w bazie, ale w żadnym pakiecie. Następne
  wydania powstają zwyczajnie, a wydarzenia pobrane ponownie dopiero wtedy mogą trafić do nich jeszcze raz.
  Historia rekordu w odtworzonej bazie (`/records/history`) kończy się na stanie kopii: wersja dostarczona później (np. korekta)
  może w niej nie występować. O tym, co dostarczono, rozstrzyga folder dostaw — kopiuj go razem z kopiami bazy.
- Jeden folder należy do jednej bazy. Dobra kopia z inną historią zatrzymuje kopiowanie (`LOCAL_COPY_FOLDER_OF_ANOTHER_STORE`)
  i odtwarzanie (`LOCAL_COPY_FOLDER_OF_SEVERAL_STORES`), a `copies` wymienia jej nazwę. Tak jest też, gdy dwie bazy wyszły
  z jednej kopii: odtworzona na próbę pracuje obok oryginału, harmonogram wrócił na stary katalog po pracy na odtworzonym
  albo najnowszej kopii nie dało się odczytać tylko w chwili odtwarzania. Zdecyduj, która baza jest właściwa; kopie drugiej
  przenieś, a jeśli ma dalej pracować, daj jej osobny folder. `restore` widzi tylko folder: jeśli zapisywała w nim jedna
  z tych baz, oddaje jej stan.
- `same_disk: true` ostrzega, że kopia nie przeżyje awarii dysku.
- Na Windows każda kopia ma własną listę dostępu (Ty, SYSTEM, administratorzy), jeśli folder leży na dysku NTFS; na exFAT
  (zwykle pendrive) plików nic nie chroni.
- Dziennik wyprzedzający zegar (data komputera na chwilę skoczyła) to `CLOCK_INCONSISTENT` i kod 1: do tej daty nic nie jest
  pobierane. Przenieś z folderu kopie z przyszłą datą i odtwórz wcześniejszą do nowego katalogu.
- `status` zwraca 1, gdy któraś kopia jest uszkodzona (`DAMAGED`), zamknięta przed tym kontem (`NO_ACCESS`, kopiowanie i
  odtwarzanie stoją) albo ma inną historię (`OTHER_STORE`, kopiowanie stoi), gdy dziennika bazy nie da się odczytać
  (`STORE_UNREADABLE` przy dobrych kopiach: nowe nie powstają) oraz gdy brakuje bazy lub folderu, i pokazuje to, co zostało.
- `newest_copy` w `status` to wiek najnowszej dobrej kopii. Kod jest 1 także wtedy, gdy takiej nie ma (`NONE`), gdy jest za stara
  (`TOO_OLD`) i gdy najnowszej nie da się otworzyć, więc nie wiadomo, czy jest dobra (`NO_ACCESS`). Za stara jest po dwóch odstępach
  `--copy-hours`, z którymi pracuje harmonogram, i godzinie, czyli gdy przepadła cała następna. `cause` mówi dlaczego: `NOT_RUNNING`
  (zestarzała się, gdy harmonogram stał, np. komputer był wyłączony; nowa powstanie po pierwszym kwadransie), `FAILED` (próby się nie
  udają, a powód i czas ostatniej są w `last`) albo `NOT_ATTEMPTED` (po ostatnim kwadransie próby nie było, np. zadanie nie ma
  `--copies-to`).
- Zapisuje jeden proces naraz: blokada katalogu danych obejmuje kwadrans i kopię.
- Odbiór w chmurze: zabicie procesu na każdej linii kopiowania i odtwarzania, wyścig sześciu procesów, zapis w trakcie
  kopiowania, dysk po cichu zapisujący inne bajty, dwie bazy z jednej kopii w jednym folderze, dziewięć za małych dysków
  z prawdziwą bazą 85 MB (kopia ok. 1 s). Produkcyjny magazyn chmurowy bez zmian.

#### Nowy komputer albo Windows od nowa

Na nowym komputerze i po instalacji Windows od nowa Twoje konto jest dla systemu kimś innym, nawet gdy nazywa się tak samo, a kopie,
foldery wydań i katalog danych na dysku NTFS otwiera tylko konto, które je założyło, oraz administrator. `status` pokazuje wtedy
`NO_ACCESS`, a `restore`, kopiowanie i harmonogram odmawiają (`LOCAL_COPY_NO_ACCESS`, `LOCAL_RUNTIME_NO_ACCESS`). Nie świadczy to o
uszkodzeniu, więc niczego nie usuwaj.

1. Pobierz i zainstaluj program poleceniami z „Windows 11: start po zalogowaniu”, ale bez ostatniego (`--initialize`): założyłoby
   nową, pustą bazę.
2. Nadaj sobie prawa do folderu kopii: w zwykłym oknie PowerShell wklej całość i potwierdź pytanie Windows o zgodę administratora.
   Wynik pokaże osobne okno. Potem powtórz to dla folderu dostaw i dla katalogu danych, jeśli ocalały, zmieniając tylko pierwszy wiersz.

   ```powershell
   $folder = "E:\gi-kopie"
   $ja = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
   $naprawa = @(
       "icacls '$folder' /setowner '*$ja' /T /Q"
       "icacls '$folder' /reset /Q"
       "icacls '$folder' /inheritance:r /grant:r '*${ja}:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F'"
       "icacls '$folder\*' /reset /T /Q"
   ) -join "; "
   Start-Process powershell -Verb RunAs -ArgumentList "-NoExit -NoProfile -Command $naprawa"
   ```

   Twoje konto i ścieżka są wpisane w polecenie, zanim Windows zapyta o zgodę. Prawa dostajesz więc Ty, także gdy zgody udziela inne
   konto administratora.
3. W zwykłym oknie, w katalogu repozytorium, odtwórz bazę z najnowszej dobrej kopii. Gdy ocalał katalog danych, pomiń ten krok.

   ```powershell
   .venv\Scripts\python -m runner.local_runtime --data-dir "$HOME\gi\dane" --copies-to "E:\gi-kopie" restore
   ```

4. Załóż zadanie w Harmonogramie zadań (IND-008) z tym samym katalogiem danych i tym samym folderem kopii.

Gdy nowa, pusta baza już powstała, najpierw zatrzymaj zadanie i zmień nazwę jej katalogu, bo `restore` nie zastępuje istniejących
danych. Dysk exFAT (zwykle pendrive) nie ma list dostępu, więc krok 2 jest tam zbędny. Na Linuksie zastępuje go
`sudo chown -R "$USER" /private/gi-kopie`.

### Magazyn bazy w chmurze: ile miejsca zostało i co się dzieje, gdy się skończy

Zajętość liczy się od bliższego z dwóch limitów: 512 MiB rozpakowanej bazy albo 60 MiB po kompresji (układ `xz-ab`).

| Stan | Co robi cykl | Co widać |
|---|---|---|
| `ok`, poniżej 75 % | zbiera i zapisuje | |
| `warn`, od 75 % | zbiera i zapisuje | ostrzeżenie w przebiegu, zgłoszenie STORAGE_SIZE |
| `alarm`, od 90 % | zbiera i zapisuje; program kończy się kodem 6, ale przebieg jest udany, więc wieczorna dostawa rusza | błąd w przebiegu, nowy komentarz w zgłoszeniu |
| `refused`, baza ponad limitem | nic nowego nie zapisuje i nie pyta źródeł (kod 7, przebieg nieudany) | błąd w przebiegu, nowy komentarz w zgłoszeniu; dostawa mówi, dlaczego nie ma nowych danych |

Po odmowie ostatnia zapisana generacja zostaje nietknięta, a obok niej jest notatka o odmowie (`gi/lease.json`). Cykl próbuje
znowu najwcześniej po 30 min, potem coraz rzadziej, aż do 6 h, i od razu po zmianie kodu, limitu albo przełącznika
(`GI_DB_COMPACT`, `GI_DB_RETENTION`, `GI_DB_LAYOUT`). Pierwszy udany zapis kończy odmowę, a zgłoszenie zamyka się samo, gdy
zajętość spadnie poniżej 75 %. Źródła nadrabiają przerwę, ale nie wróci to, co źródło zdążyło usunąć ze swojej listy.
Stan magazynu bez zapisywania: `python -m runner.dbstore check`.

Gdy ostatnia zapisana generacja jest uszkodzona, cykl sam wraca do poprzedniej i pracuje dalej. Dostajesz wtedy osobne zgłoszenie
STORAGE_FELL_BACK z zakresem utraconych danych. Zamyka się ono samo 72 godziny po ostatnim powrocie.

`GI_DB_COMPACT=1` zmniejsza rozpakowaną bazę o ok. 10 % (kopia prawdziwej bazy z grudnia 2026: 84,7 → 76,4 MB), czyli daje kilka
tygodni. `GI_DB_RETENTION=apply` zwolni miejsce dopiero, gdy bramka magazynu przyjmie nazwy `gi/archive/…`: do tego czasu
archiwum nie powstaje i nic nie jest usuwane.

#### Pojemność na lata: tomy historii (propozycja, nic jej nie używa; włączenie = decyzja właściciela)

Stan z 22 XII 2026: 109,5 MB rozpakowanej bazy, 8,1 MB po kompresji, przyrost 2,2–2,9 MB na dobę. Limit 512 MiB wypada między
**18 V a 4 VII 2027** (90 % od 29 IV, 75 % od 2 IV), limit 60 MiB po kompresji ok. IX 2027. Co zajmuje miejsce (kopia z 10 XII, 84,7 MB):

| Tabela | Udział z indeksami | Przyrost MB/dobę | Udział po xz | Powtórzenia |
|---|---|---|---|---|
| `observations` | 24 % | 0,04 | 12 % | |
| `voting_votes` | 20 % | 0,73 | 10 % | nazwisko i klub przy każdym z 222 tys. głosów: 11 MB |
| `records` | 20 % | 0,36 | 29 % | |
| `record_revisions` | 18 % | 0,35 | 28 % | bieżąca treść drugi raz (jest w `records`): 9,5 MB |
| `changes`, `event_log`, `fetch_receipts`, `runs`, inne | 18 % | 0,71 | 21 % | start i koniec przebiegu w `event_log` i w `runs`: 4 MB |

Porównane drogi, każda za 0 zł:

| Droga | Rozpakowana baza po 1 / 3 / 5 latach | Kiedy koniec miejsca | Ocena |
|---|---|---|---|
| bez zmian | 0,96 / 2,7 / 4,5 GB | V–VII 2027 | |
| `GI_DB_COMPACT=1` | jednorazowo −10 % | +1–3 tygodnie | tylko zapas |
| usunięcie powtórzeń z tabeli wyżej | jednorazowo −32 %; 0,46 / 1,3 / 2,1 GB | luty 2028 | nowy schemat: zmiana wszystkich czytelników i aplikacji |
| treść spakowana w wierszu (zlib ze słownikiem) | −19 %, ale po xz +20 % | VIII–IX 2027 | przybliża drugi limit, nowy schemat |
| limit odczytu 1 GiB zamiast 512 MiB | jak bez zmian | VIII–X 2027 (limit po kompresji) | jedna stała; **rezerwa**, ale pakowanie w każdym cyklu trwa 2–3 min zamiast 10 s i bierze ok. 3 GB pamięci |
| **tomy historii** | część w cyklu 0,39 / 0,68 / 0,98 GB | **ok. I 2029**, z limitem 1 GiB ok. 2030 | te same wiersze, schemat i czytelnicy; **zalecane** |

Tomy: cykl trzyma część gorącą (rekordy, serie, obserwacje, stan źródeł, ostatnie 35–66 dni historii), a starsze miesiące leżą
w plikach zapisanych raz. Złożenie daje tę samą bazę schematu 1. `runner/volumes.py` działa dziś tylko na plikach z wiersza poleceń:

```sh
python -m runner.volumes split --db kopia.sqlite3 --out podzial      # oryginał tylko do odczytu; wynik powstaje cały albo wcale
python -m runner.volumes merge --from podzial --out zlozona.sqlite3  # cofnięcie
python -m runner.volumes_proof kopia.sqlite3 zlozona.sqlite3 --edition 2026-12-01 --history 0   # wiersze, schemat i czytelnicy
```

Miesiąc zamyka się dopiero 35 dni po swoim końcu, a baza zaczyna się w listopadzie 2026, więc przed **5 I 2027** `split` odmówi
(„żaden cały miesiąc nie jest jeszcze dość stary; nic nie zapisano”, kod 1). Do wcześniejszej próby na kopii: `--today 2027-01-05`.

Sprawdzone na kopii prawdziwej bazy: 338 957 wierszy, schemat i 79 wyników czytelników (pakiet dnia, plan redakcji, eksport
portalu v1 i v2, dziennik audytu, wszystkie ścieżki API; 5 wydań) identyczne po podziale i złożeniu; po `VACUUM` także bajt
w bajt. Zabicie w połowie i pełny dysk zostawiają oryginał nietknięty i żadnego wyniku. Dowód porównuje wiersze (z rowid)
i schemat, nie sumę pliku, bo układ stron zależy od kolejności zapisów. `tomy.json` ma skrót całej bazy sprzed podziału: gdy
złożona różni się od niego (np. ze spisu zniknął tom) albo skrótu brakuje, `merge` kończy się kodem 1 i nic nie zapisuje.

| | po roku | po 3 latach | po 5 latach |
|---|---|---|---|
| cała baza: rozpakowana / po xz | 0,96 GB / 80 MB | 2,7 GB / 227 MB | 4,5 GB / 375 MB |
| część gorąca: rozpakowana / po xz | 0,39 GB / 33 MB | 0,68 GB / 57 MB | 0,98 GB / 83 MB |
| tomy po xz (jedna kopia) | 47 MB | 142 MB | 237 MB |
| zapisy KV na dobę przy 96 cyklach (limit 1000): całość / z tomami | 576 / 384 | 1248 / 480 | 1920 / 576 |
| magazyn KV z tomami: gorąca ×2, tomy ×2 (limit konta 1 GB) | 160 MB | 400 MB | 640 MB |
| `merge`: złożenie i sprawdzenie skrótu całości, po połowie czasu | 30–40 s, 0,3 GB pamięci | ok. 2 min | ok. 3 min |

Zmierzone: przyrost 1–10 XII, podział i złożenie prawdziwej kopii oraz 27 miesięcy tego przyrostu powielonego na kopii (po 12
miesiącach 5,2 mln wierszy, złożona baza identyczna z niedzieloną), a przy 12 miesiącach także czas, pamięć i rozmiar po xz.
Cała baza ma po xz 5,9 MB na początku i 78,7 MB po 360 dniach przyrostu (rozpakowana: 84,7 i 940 MB). Wartości po 3 i 5 latach to
prognoza liniowa: zmieni je nowe źródło albo gęstszy kalendarz Sejmu. Czasy pochodzą z obciążonego komputera prób, nie z GitHuba.

**Kto musiałby umieć czytać tomy:** `runner/dbstore.py` (manifest, odczyt całości, `restore-prev`) i `runner/cycle.py` (zapis
części gorącej, zamykanie miesiąca, pakiet dnia z całości). Dostawa (`tools/Build-CloudGiPackage.py`) czyta przez `dbstore`,
a aplikacja, eksporty i lokalny harmonogram dostają złożoną bazę, więc zostają bez zmian. Bramka magazynu przyjmuje już wolne
nazwy `gi/db/A/10.xz`…`99.xz` (stan z 16 XII, sprawdzić przed włączeniem). To ok. 250 wierszy kodu i testy: jedna paczka
z osobnym odbiorem.

**Terminy.** Decyzja najpóźniej **31 III 2027** (przy szybszym przyroście 90 % wypada 29 IV): tydzień na wpięcie i odbiór,
tydzień cykli tylko z planem podziału, potem jeden miesiąc historii na dobę i dwa tygodnie obserwacji. Bez decyzji do 29 IV
zostaje rezerwa: limit 1 GiB.

**Zatrzymać, gdy** złożona baza różni się choćby jednym wierszem, odczyt zwrotny którejś kopii tomu się nie zgadza, dostawa
nie złoży pakietu albo część gorąca nie maleje po zamknięciu miesiąca. Miesiąc zostaje wtedy niezamknięty, a baza niepodzielona.

**Cofnięcie:** złożyć bazę poleceniem `merge` z przykładu wyżej i zapisać ją w magazynie; tomy zostają nietknięte. Jak zatrzymać
i wznowić cykl oraz jaką datę wpisać po `--not-before`, mówi punkt 5 rozdziału „Baza z chmury” niżej. Bez `--apply` pierwsze
polecenie niczego nie zapisuje.

```sh
python -m runner.dbstore restore-file zlozona.sqlite3 --not-before 2026-12-05T19:45:00Z --apply
python -m runner.dbstore check-all
```

Dopóki całość mieści się w limicie odczytu (bez zmiany limitu do V–VII 2027, z limitem 1 GiB do VIII–X 2027), wraca się jednym
zapisem; później tylko do bazy lokalnej, której limity magazynu nie dotyczą. Utrata obu kopii jednego tomu to utrata historii
tego miesiąca: rekordy i serie zostają, głosy można pobrać ponownie, wcześniejszych wersji treści nie.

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
- Doba 112 cykli po trzy części to 562 zapisy, 336 usunięć i 1573 odczyty (A/B: 450, 0 i 898) przy darmowych 1000, 1000
  i 100 000. W magazynie leży najwyżej pięć generacji, dwa sloty A/B i resztki przerwanych zapisów z ostatniej godziny. Ponad
  500 MiB generacji cykl nie zapisze, więc razem to najwyżej ok. 650 MB z darmowego 1 GB.
- Gdy baza nie mieści się w magazynie (`refused`, rozdział wyżej), cykl zapisuje tylko notatkę `gi/lease.json`: meta, wszystkie
  trzy generacje i spis zostają bez zmian, a sprzątanie czeka do następnego udanego zapisu.
- Odbiór na magazynie syntetycznym: proces przerwany po każdej zmianie w magazynie, dwaj piszący w każdym miejscu cyklu,
  opóźniona widoczność, uszkodzone części, odmowy bramki, doba z licznikiem operacji, przejście A/B → generacje → A/B przy
  dawnym czytelniku i odtworzenie trzeciej, gdy dwie nowsze są zepsute. Produkcyjny magazyn chmurowy bez zmian.

#### Uszkodzona bieżąca baza w układzie A/B

24 grudnia 2026 cykl ruszył osiem sekund po poprzednim. Magazyn pokazał mu jeszcze starą metę, więc zapisał bazę do slotu,
w którym leżała już nowa. Meta wskazywała potem bazę, której nie było, i każdy następny cykl stawał z kodem 3. Od tej zmiany:

- Cykl w chmurze zapisuje bazę, metę i pakiet dnia najwcześniej 120 s po swoim starcie (`KV_VISIBLE_AFTER`) i po ponownym odczycie
  mety. Zadania czekają na siebie w kolejce, więc zapis poprzedniego powinien być wtedy widoczny. Najkrótsze cykle trwają przez to
  ok. 2 minuty zamiast pół. Tak samo czeka ręczne `restore-file`.
- Gdy bieżąca baza dalej nie zgadza się z metą po 10 minutach od zapisu, a poprzednia jest cała, cykl pracuje na poprzedniej.
  Zgłasza to ostrzeżeniem i polem `fell_back` w podsumowaniu. Sprawdza sumy, schemat i to, czy dane nie są starsze niż koniec okna
  ostatniego pakietu dnia zapisany w mecie. Tuż przed zapisem czyta bieżącą jeszcze raz i zostawia ją, gdy jest jednak cała.
  Brakujący kwadrans źródła oddają jeszcze raz.
- Kod 3 zostaje, gdy poprzedniej też brakuje, gdy pakiet dnia objął nowsze dane, gdy bieżącą odtworzył człowiek albo gdy włączone są
  generacje `xz-gen`. Powód jest
  w komunikacie, a dalej prowadzi następny rozdział.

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

6. Gdy magazyn w chmurze jest całkiem pusty, zrób to samo co w punkcie 5 z poleceniem `restore-file` i dopisanym
   `--empty-store --last-generation NUMER`. `NUMER` to `generation` z podsumowania ostatniego udanego cyklu. Bez niego generacje
   liczą się od 1, a projekcja publiczna odmawia numerów nie wyższych niż ostatni opublikowany.

   Cykl wznów od razu, jak w punkcie 5. Nowa meta nie zna jednak końca ostatniego wydania, więc pakiety dnia nie powstaną, dopóki
   raz go nie podasz. Zrób to po 20:45 w dniu, którego wydanie nie jest jeszcze dostarczone: znów zatrzymaj `gi.yml`, a gdy jego
   przebieg się skończy, uruchom w oknie z punktu 1 jeden cykl na komputerze. W ostatnim wierszu wpisz koniec okna ostatniego
   dostarczonego wydania, bo pakiet obejmie wszystko od tej chwili:

   ```powershell
   $env:GI_CYCLE_LOCAL_WRITER = "1"
   $env:GI_DB_LAYOUT = "xz-ab"
   $env:GI_BRIEF_SINCE = "2026-12-05T19:45:00Z"
   ```

   ```sh
   python -m runner.cycle
   ```

   Potem wznów `gi.yml`. Robocza kopia bazy zostaje w folderze `gi-runner-data` w katalogu tymczasowym systemu. Usuń ją.

7. Gdy zginęła albo zepsuła się sama meta („brak gi/meta.json”, „meta nie jest poprawnym JSON”), bazy nadal leżą w magazynie i nie
   trzeba pliku. Miejsca baz to `A` i `B`, a w układzie generacji nazwy z `generations.slots` ostatniego udanego cyklu. Wypróbuj
   każde bez zapisu:

   ```sh
   python -m runner.dbstore restore-meta A
   python -m runner.dbstore restore-meta B
   ```

   Wybierz to z najpóźniejszym `data_at` (z równych dowolne). `newer` wymienia całe bazy nowsze od sprawdzanej: puste (`{}`) znaczy,
   że takiej nie ma, a `null` (w układzie generacji, a przy `A` i `B` także po przerwanej pierwszej próbie jego włączenia), że program
   nie zna nazw wszystkich i rozstrzyga samo `data_at`. Potem, przy cyklu zatrzymanym jak w punkcie 5, zapisz. Zamiast `MIEJSCE`
   wpisz wybrane, zamiast `KONIEC_OKNA` koniec okna ostatniego dostarczonego wydania (w postaci jak w punkcie 5), bo nowa meta go
   nie zna, a zamiast `NUMER` to samo co w punkcie 6:

   ```sh
   python -m runner.dbstore restore-meta MIEJSCE --not-before KONIEC_OKNA --last-generation NUMER --apply
   ```

   Polecenie sprawdza całą bazę i zapisuje samą metę, więc żadnej bazy nie nadpisuje. Starszą bazę, a przy `null` każdą,
   przyjmie tylko z dopisanym `--take-older`, bo następne cykle zastąpią wtedy nowszą. Dalej jak w punkcie 6: cykl wznów od razu,
   a wieczorem uruchom jeden z `GI_BRIEF_SINCE`. W układzie generacji niewybrana najnowsza znika sama po ponad godzinie pracy cyklu,
   a starsze niewybrane zostają i zajmują miejsce, bo program ich już nie zna.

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
