"""IND-008/009 na Windows: to, co Linux daje przez prawa pliku, fsync katalogu i posix_fadvise. Bez dodatkowych pakietów."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import mmap
import os
import struct
import time


def _sid(authority, *parts):
    return struct.pack(f"<BB6s{len(parts)}L", 1, len(parts), authority.to_bytes(6, "big"), *parts)


SYSTEM_AND_ADMINISTRATORS = {_sid(5, 18), _sid(5, 32, 544)}      # odczytają wszystko i tak, jak root na Linuksie
FILE_OWNER = {_sid(3, 0), _sid(3, 4)}                            # CREATOR OWNER i OWNER RIGHTS: właściciel pliku, sprawdzany osobno
ALLOW, DENY = 0, 1
# Dla `status`: co wiadomo o prywatności katalogu danych, a czego zwykły program nie sprawdzi.
PRIVACY = {"access": "OWNER_AND_ADMINISTRATORS", "not_checked": ["CLOUD_SYNC", "DISK_ENCRYPTION"]}
PATIENCE_SECONDS = 5


def _library(name):
    return ctypes.WinDLL(name, use_last_error=True)


def _checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def _me():
    """SID użytkownika, na którego prawach działa ten proces."""
    raw, size, process_token = ctypes.create_string_buffer(256), wintypes.DWORD(), wintypes.HANDLE(-4)
    _checked(_library("advapi32").GetTokenInformation(process_token, 1, raw, len(raw), ctypes.byref(size)))
    at = ctypes.c_void_p.from_buffer(raw).value - ctypes.addressof(raw)
    return raw.raw[at:at + 8 + 4 * raw.raw[at + 1]]


def _access(path):
    """Właściciel i lista dostępu pliku albo katalogu, w postaci binarnej (SECURITY_DESCRIPTOR_RELATIVE)."""
    read, size, owner_and_list = _library("advapi32").GetFileSecurityW, wintypes.DWORD(), 1 | 4
    read(str(path), owner_and_list, None, 0, ctypes.byref(size))
    raw = ctypes.create_string_buffer(size.value)
    _checked(read(str(path), owner_and_list, raw, size, ctypes.byref(size)))
    return raw.raw


def only_mine(raw, me):
    """Czy lista dostępu dopuszcza tylko `me`, SYSTEM i administratorów. Zakaz może ją najwyżej zawęzić, a wpisu innego rodzaju nie
    zgadujemy. Brak listy to dostęp dla każdego; tak odpowiada też dysk bez praw dostępu, np. exFAT."""
    def sid(at):
        return raw[at:at + 8 + 4 * raw[at + 1]]
    owner, entries = struct.unpack_from("<4xL8xL", raw)
    allowed = SYSTEM_AND_ADMINISTRATORS | {me}
    if not entries or sid(owner) not in allowed:
        return False
    at = entries + 8
    for _ in range(struct.unpack_from("<H", raw, entries + 4)[0]):
        kind, size = struct.unpack_from("<BxH", raw, at)
        if kind != DENY and (kind != ALLOW or sid(at + 8) not in allowed | FILE_OWNER):
            return False
        at += size
    return True


def private(path):
    return only_mine(_access(path), _me())


def move(source, target):
    """Zmiana nazwy, która przetrwa zanik zasilania: wraca dopiero po zapisaniu na dysku, bo katalogu nie da się tu utrwalić osobno.
    Program, który akurat czyta świeży plik (antywirus, indeks wyszukiwania), nie pozwala przez chwilę zmienić nazwy jego katalogu."""
    rename, write_through, deadline = _library("kernel32").MoveFileExW, 8, time.monotonic() + PATIENCE_SECONDS
    while not rename(str(source), str(target), write_through):
        error = ctypes.WinError(ctypes.get_last_error())
        if not isinstance(error, PermissionError) or time.monotonic() > deadline:
            raise error
        time.sleep(0.25)


def reader(path):
    """Plik do odczytu wprost z nośnika, a nie z pamięci systemu (FILE_FLAG_NO_BUFFERING: całymi sektorami)."""
    import msvcrt
    create, no_buffering = _library("kernel32").CreateFileW, 0x20000000
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 7, None, 3, no_buffering, None)      # GENERIC_READ, bez blokowania innych, OPEN_EXISTING
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())           # z numerem błędu, którego open() nie podaje
    return open(msvcrt.open_osfhandle(handle, os.O_RDONLY), "rb", buffering=0)


def digest(path):
    """Suma SHA-256 tego, co jest na nośniku."""
    total = hashlib.sha256()
    with reader(path) as stream, mmap.mmap(-1, 1 << 20) as block, memoryview(block) as sectors:
        while (count := stream.readinto(sectors)) == len(sectors):
            total.update(sectors)
        total.update(sectors[:count])                            # niepełny blok jest ostatni
    return total.hexdigest()
