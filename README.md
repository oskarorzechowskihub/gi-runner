# gi-runner

Zbieranie publicznych źródeł GI (Świat Dzisiaj) co 15 minut w GitHub Actions, bez komputera właściciela.
Repozytorium zawiera wyłącznie kod `gi_sources` i workflow — bez danych i bez sekretów. Baza między cyklami leży w Workers KV właściciela, dostępnej wyłącznie przez pośrednika z jednym wiązaniem do tej przestrzeni (sekret repozytorium, bez tokenu Cloudflare). Logi zawierają tylko liczby i statusy. Licencja: wszelkie prawa zastrzeżone (brak pliku LICENSE).

### Prywatny dziennik GI (GI-067, kandydat)

Domyślny eksport i API pozostają w formacie `sd-audit/1`. Odbiorcy z włączoną obsługą v2 mogą jawnie wybrać `audit-export --schema sd-audit/2 --out <prywatny-plik>` albo parametr `schema=sd-audit/2` w prywatnym API audytu. V2 podaje dokładną liczbę ponowień albo `UNKNOWN` i nie jest kontraktem publicznej projekcji. Wcześniejsze ID zdarzeń zachowują się tak samo: nie wolno podmieniać v1 przez v2 pod tym samym ID. Nie włączać v2 w istniejącym importerze przed odebraniem kompatybilnego odbiorcy.
