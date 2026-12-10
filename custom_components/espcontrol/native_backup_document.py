"""Check the EPCF wire document before accepting a panel's backup.

The firmware's PanelConfigReader and PanelConfigV2Reader define this format.
Check the saved bytes and their references here without translating layouts or
applying editor migrations. Keep the original document for the panel to restore.
"""

from dataclasses import dataclass
from struct import Struct, unpack_from

_HEADER = Struct("<4sHHIHH")
_RECORD = Struct("<BH")
_NO_ID = 0xFFFF
_PROFILE, _STRING, _ENTITY, _PAGE, _CARD, _NAVIGATION, _SETTING = range(1, 8)
_ENTITY_FIELDS = (0, 4)
_TYPE_FIELD = 6


def _check(condition: bool) -> None:
    if not condition:
        raise ValueError("Malformed native panel document")


def _records(payload: bytes, count: int, max_record_bytes: int):
    offset = _HEADER.size
    for _ in range(count):
        _check(offset + _RECORD.size <= len(payload))
        kind, size = _RECORD.unpack_from(payload, offset)
        offset += _RECORD.size
        end = offset + size
        _check(size <= max_record_bytes and end <= len(payload))
        yield kind, payload[offset:end]
        offset = end
    _check(offset == len(payload))


def _check_flat(payload: bytes, count: int, profile: str) -> None:
    _check(1 <= count <= 128)
    seen: set[tuple[int, bytes | int]] = set()
    for kind, body in _records(payload, count, 4096):
        if kind == _PROFILE:
            _check(0 < len(body) <= 64 and body.decode() == profile)
            identity = (kind, 0)
        elif kind in (2, 3):  # Button or subpage slot.
            _check(bool(body) and 1 <= body[0] <= 32)
            body[1:].decode()
            identity = (kind, body[0])
        else:
            _check(kind == 4 and len(body) >= 2 and 1 <= body[0] <= 63 and body[0] < len(body))
            body[1:].decode()
            identity = (kind, body[1 : 1 + body[0]])
        _check(identity not in seen)
        seen.add(identity)
    _check((_PROFILE, 0) in seen)


@dataclass(frozen=True, slots=True)
class _Page:
    parent: int
    owner: int
    order: int
    flags: int


@dataclass(frozen=True, slots=True)
class _Card:
    page: int
    slot: int
    fields: dict[int, int]
    raw_source: int


def _read_card(body: bytes) -> _Card:
    _check(len(body) >= 9)
    page, slot, mask, flags = unpack_from("<HHHB", body, 2)
    _check(page != _NO_ID and slot > 0 and mask <= 0x1FF and flags <= 2)
    _check(len(body) == 9 + 2 * (mask.bit_count() + (flags == 1)))
    _check(flags != 2 or (page == 0 and mask == 0))
    positions = [index for index in range(9) if mask & (1 << index)]
    values = unpack_from(f"<{len(positions)}H", body, 9)
    _check(all(0 < value < _NO_ID for value in values))
    raw_source = unpack_from("<H", body, len(body) - 2)[0] if flags == 1 else 0
    _check(raw_source != _NO_ID)
    return _Card(page, slot, dict(zip(positions, values, strict=True)), raw_source)


def _check_graph(payload: bytes, count: int, profile: str) -> None:
    _check(len(payload) <= 512 * 1024 and 2 <= count <= (len(payload) - _HEADER.size - 4) // 6)
    strings: dict[int, bytes] = {}
    entities: dict[int, int] = {}
    pages: dict[int, _Page] = {}
    cards: dict[int, _Card] = {}
    navigation: dict[int, int] = {}
    settings: dict[int, int] = {}
    seen: set[tuple[int, int]] = set()

    for kind, body in _records(payload, count, 4097):
        if kind == _PROFILE:
            _check(0 < len(body) <= 64 and body.decode() == profile)
            identity = 0
        else:
            _check(len(body) >= 2)
            identity = unpack_from("<H", body)[0]
            _check(identity != _NO_ID and (identity > 0 or kind == _PAGE))
        _check((kind, identity) not in seen)
        seen.add((kind, identity))
        if kind == _PROFILE:
            continue
        if kind == _STRING:
            value = body[2:]
            _check(bool(value))
            value.decode()
            strings[identity] = value
        elif kind == _PAGE:
            _check(len(body) == 9)
            page = _Page(*unpack_from("<HHHB", body, 2))
            _check(page.flags <= 2 and page.order != _NO_ID)
            _check(page.flags != 2 or (identity > 0 and page.parent == 0 and page.order == 0))
            pages[identity] = page
        elif kind == _CARD:
            cards[identity] = _read_card(body)
        else:
            _check(kind in (_ENTITY, _NAVIGATION, _SETTING) and len(body) == 4)
            target = unpack_from("<H", body, 2)[0]
            _check(target != _NO_ID)
            if kind == _ENTITY:
                entities[identity] = target
            elif kind == _NAVIGATION:
                navigation[identity] = target
            else:
                settings[identity] = target

    _check((_PROFILE, 0) in seen and 0 in pages)
    root = pages[0]
    _check(root.parent == root.owner == _NO_ID and root.flags == 0)
    _check(all(target in strings for target in entities.values()))
    _check(len({page.owner for page in pages.values()}) == len(pages))
    _check(len({(card.page, card.slot) for card in cards.values()}) == len(cards))

    for identity, page in pages.items():
        _check(page.order == 0 or page.order in strings)
        if identity:
            _check(page.parent in pages and page.owner in cards and cards[page.owner].page == page.parent)
            # A child can be one or two folders below Home. This also rejects cycles.
            _check(page.parent == 0 or pages[page.parent].parent == 0)
    for card in cards.values():
        _check(card.page in pages and (card.raw_source == 0 or card.raw_source in strings))
        _check(all(value in (entities if field in _ENTITY_FIELDS else strings) for field, value in card.fields.items()))
    for owner, target in navigation.items():
        _check(target != 0 and target in pages and owner in cards and pages[target].owner == owner)
        _check(strings.get(cards[owner].fields.get(_TYPE_FIELD, 0)) == b"subpage")
    keys = set()
    for identity, target in settings.items():
        _check(identity in strings and (target == 0 or target in strings))
        key = strings[identity]
        _check(len(key) <= 63 and key not in keys)
        keys.add(key)


def validate_native_backup(payload: bytes, document_version: int, profile: str) -> None:
    """Validate the wire structure and its embedded profile without rewriting it."""
    _check(len(payload) >= _HEADER.size)
    magic, version, header_size, body_size, count, flags = _HEADER.unpack_from(payload)
    _check(
        magic == b"EPCF"
        and version == document_version
        and header_size == _HEADER.size
        and body_size == len(payload) - header_size
        and flags == 0
    )
    if version == 1:
        _check_flat(payload, count, profile)
    else:
        _check(version == 2)
        _check_graph(payload, count, profile)
