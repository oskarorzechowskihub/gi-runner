"""Skip an already published edition in the existing daily GI workflow."""

import argparse
from datetime import date
import json
from pathlib import Path
import runpy


def projection_required(store, prefix, edition):
    pointer = store.pointer()
    if pointer is None:
        return True
    generation = pointer['current']
    key = f'{prefix}/snapshots/{generation}/index.json'
    raw = store.values([key]).get(key)
    if raw is None:
        raise ValueError('Aktywny indeks KV chwilowo niedostępny. Ponów po propagacji.')
    index = json.loads(raw)
    if index['contract'] != 'gi-portal-current/1' or type(index['generation']) is not int or str(index['generation']) != generation:
        raise ValueError('Aktywny indeks nie odpowiada wskaźnikowi GI.')
    return date.fromisoformat(index['edition_date']) < edition


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    parser.add_argument('--publisher', type=Path, required=True)
    args = parser.parse_args()
    publisher = runpy.run_path(str(args.publisher))
    try:
        needed = projection_required(publisher['CloudflareKv'](), publisher['PREFIX'], args.date)
    except (ValueError, KeyError, TypeError, RuntimeError) as error:
        raise SystemExit(f'Sprawdzenie publicznego GI: {error}') from None
    print(f'required={str(needed).lower()}')


if __name__ == '__main__':
    main()
