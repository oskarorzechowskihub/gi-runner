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
  nie uruchamia produkcji, nie publikuje, nie generuje jeszcze dziennej dostawy
  redakcyjnej. To część IND-008, nie rozwiązanie całego IND-007/009/010/016/019.
- Odbiór lokalny: syntetyczne odpowiedzi + rzeczywiste SQLite, doba 96 slotów
  w kontrolowanym zegarze, restart i zabicie osobnego procesu także podczas
  trwającej transakcji; brak rzeczywistej 24-godzinnej pracy na serwerze,
  potwierdzenia kosztu utrzymania, migracji produkcyjnej bazy i odtworzenia
  z niezależnej kopii. Nadal wymagana decyzja właściciela przed aktywacją.

```sh
python -m unittest discover -s tests -p test_codex_local_runtime.py -v
```
