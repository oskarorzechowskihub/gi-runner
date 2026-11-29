# gi-runner

Zbieranie publicznych źródeł GI (Świat Dzisiaj) co 15 minut w GitHub Actions, bez komputera właściciela.
Repozytorium zawiera wyłącznie kod `gi_sources` i workflow — bez danych i bez sekretów. Baza między cyklami leży w Workers KV właściciela, dostępnej wyłącznie przez pośrednika z jednym wiązaniem do tej przestrzeni (sekret repozytorium, bez tokenu Cloudflare). Logi zawierają tylko liczby i statusy. Licencja: wszelkie prawa zastrzeżone (brak pliku LICENSE).
