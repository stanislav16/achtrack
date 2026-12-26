"""Save reader for Clair Obscur: Expedition 33 (EXPEDITION_<slot>.sav).

An Unreal save (GVAS) in the property layout Unreal has used since 5.4, where every value is
tagged with its complete type. Nothing is compressed or encrypted and everything is named.

The game keeps a quest log, and each objective in it is not started, in progress or done
(E_QuestStatus 0, 1, 2). The main quest has one objective per place, so "find your way through
Flying Waters" is that objective being done.

How that was established: two saves of the same quest log were compared. One was written six
minutes into the prologue: its first objective is in progress and every other is not started. The
other was written at the camp after Flying Waters: the first three are done, the fourth, Ancient
Sanctuary, is in progress, and the rest are not started. The later places follow the same pattern
but have not been seen done.

Only achievements the save plainly proves are stated. Ones about a moment in a battle (break an
enemy, Overcharge) leave no trace in it, and a few others leave one that could mean something
else (weapons are also found already upgraded). Those are left to the game's own report.
"""
import re
import struct

NAME = "Clair Obscur: Expedition 33"

SAVE_CLASS = b"/Game/Gameplay/Save/SaveObjects/BP_SaveGameObject_V"
COMPLETE_TYPE_NAMES = 1012      # the Unreal 5 file version that brought in this property layout
MAX_DEPTH = 40
DONE = "E_QuestStatus::NewEnumerator2"

# Objectives of the main quest, by the number they start with.
PLACES = {
    1: "LUMIERE", 2: "SPRING_MEADOWS", 3: "FLYING_WATERS", 4: "ANCIENT_SANCTUARY", 5: "GESTRAL_VILLAGE",
    6: "ESQUIES_NEST", 7: "STONE_WAVE_CLIFFS", 8: "FORGOTTEN_BATTLEFIELD", 9: "GRANDIS_STATION",
    10: "OLD_LUMIERE", 11: "FIRST_AXON", 12: "SECOND_AXON", 13: "MONOLITH", 14: "PAINTRESS",
}
LOST_GESTRALS = 9
JOURNALS = 49
RECORDS = 33

NUMBERS = {
    "IntProperty": "<i", "Int8Property": "<b", "Int16Property": "<h", "Int64Property": "<q",
    "UInt16Property": "<H", "UInt32Property": "<I", "UInt64Property": "<Q",
    "FloatProperty": "<f", "DoubleProperty": "<d",
}
TEXTS = ("StrProperty", "NameProperty", "EnumProperty", "ObjectProperty")
# Structs stored as plain bytes when they sit inside a list or a map.
PLAIN_STRUCTS = {"Guid": 16, "Vector": 24, "Rotator": 24, "Quat": 32, "DateTime": 8, "LinearColor": 16}
# The slot itself. The game's dated copies beside it (EXPEDITION_0_2026_12_26_...) are older states
# of the same slot, and reading them too would set the progress counts back.
SLOT_NAME = re.compile(r"EXPEDITION_\d+\.sav$", re.IGNORECASE)
OWN_SUFFIX = re.compile(r"_\d+_[0-9A-F]{32}$")


class _In:
    def __init__(self, data):
        self.d, self.p = data, 0

    def take(self, n):
        if n < 0 or self.p + n > len(self.d):
            raise ValueError("the save ends before its data does")
        chunk = self.d[self.p:self.p + n]
        self.p += n
        return chunk

    def number(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def count(self):
        n = self.number("<i")
        if not 0 <= n <= len(self.d):
            raise ValueError("impossible count in the save")
        return n

    def text(self):
        n = self.number("<i")
        if n >= 0:
            return self.take(n).decode("utf-8", "replace").rstrip("\0")
        return self.take(-n * 2).decode("utf-16-le", "replace").rstrip("\0")


def _type(r, depth=0):
    """A complete type: its name, and the types it is made of."""
    if depth > MAX_DEPTH:
        raise ValueError("types nested too deeply")
    name = r.text()
    return name, [_type(r, depth + 1) for _ in range(r.count())]


def _element(r, kind, depth):
    name, parts = kind
    if name in NUMBERS:
        return r.number(NUMBERS[name])
    if name in TEXTS:
        return r.text()
    if name == "BoolProperty":
        return r.number("<B") != 0
    if name == "ByteProperty":
        return r.text() if parts else r.number("<B")
    if name == "StructProperty":
        struct_name = parts[0][0] if parts else ""
        if struct_name in PLAIN_STRUCTS:
            return r.take(PLAIN_STRUCTS[struct_name]).hex()
        return _properties(r, depth + 1)
    raise ValueError("a type this reader does not know: " + name)


def _value(r, kind, flags, depth):
    name, parts = kind
    if name == "BoolProperty":
        return bool(flags & 0x10)
    if name == "StructProperty" and flags & 0x08:       # stored in the struct's own binary form
        return None
    if name in ("ArrayProperty", "SetProperty"):
        if name == "SetProperty":
            r.count()
        return [_element(r, parts[0], depth) for _ in range(r.count())]
    if name == "MapProperty":
        r.count()
        out = {}
        for _ in range(r.count()):
            key = _element(r, parts[0], depth)
            out[str(key)] = _element(r, parts[1], depth)
        return out
    return _element(r, kind, depth)


def _properties(r, depth=0):
    if depth > MAX_DEPTH:
        raise ValueError("values nested too deeply")
    out = {}
    while True:
        name = r.text()
        if name == "None":
            return out
        kind = _type(r)
        size = r.count()
        flags = r.number("<B")
        if flags & 0x01:
            r.take(4)                       # its place in a fixed-size list
        if flags & 0x02:
            r.take(16)                      # a guid
        if flags & 0x04 and r.number("<B") & 0x02:
            r.take(5)                       # notes on what was overridden
        end = r.p + size
        try:
            value = _value(r, kind, flags, depth)
        except ValueError:
            value = None                    # not a value this reader needs; the size says where it ends
        r.p = end
        out[OWN_SUFFIX.sub("", name)] = value


def can_read(filename: str, data: bytes) -> bool:
    return (SLOT_NAME.match(filename) is not None and data[:4] == b"GVAS" and len(data) > 2000 and SAVE_CLASS in data[:4000]
            and struct.unpack_from("<i", data, 12)[0] >= COMPLETE_TYPE_NAMES)


def read(filename: str, data: bytes) -> dict:
    if not can_read(filename, data):
        raise ValueError("not an Expedition 33 save slot")
    r = _In(data)
    r.take(4 + 12 + 6 + 4)                  # magic, three versions, engine version, changelist
    r.text()                                # branch
    r.take(4)
    r.take(r.count() * 20)                  # custom versions
    r.text()                                # the save's class
    r.take(1)
    save = _properties(r)

    quests = save.get("QuestStatuses")
    if not isinstance(quests, dict) or not isinstance(quests.get("Main_GoldenPath"), dict):
        raise ValueError("this save has no quest log where the reader expects it")
    done = {}
    for quest, state in quests.items():
        for objective, status in ((state or {}).get("ObjectivesStatus") or {}).items():
            done[quest + "/" + objective] = status == DONE
    people = [p for p in (save.get("CharactersCollection") or {}).values() if isinstance(p, dict)]
    items = [name for name, n in (save.get("InventoryItems") or {}).items() if n]
    return {
        "TimePlayed": save.get("TimePlayed"),
        "HighestLevel": max([p.get("CurrentLevel") or 0 for p in people] or [0]),
        "LuminaPointsUsed": sum(p.get("LuminaFromConsumables") or 0 for p in people),
        "Journals": sum(name.startswith("Journal_") for name in items),
        "MusicRecords": sum(name.startswith("MusicRecord_") for name in items),
        "Done": done,
    }


def achievements(values: dict) -> dict:
    done = values["Done"]
    out = {}
    for objective, is_done in done.items():
        quest, _, name = objective.partition("/")
        number = name.partition("_")[0]
        if quest == "Main_GoldenPath" and number.isdigit() and int(number) in PLACES:
            out[PLACES[int(number)]] = is_done
    out["LUMIERE_MIME"] = done.get("Quests_LumiereAct1/DefeatMime", False)
    out["FIRST_LUMINA_POINT"] = values["LuminaPointsUsed"] > 0
    out["LOST_GESTRALS"] = (sum(is_done for name, is_done in done.items()
                                if name.startswith("Bonus_LostGestrals/FindLostGestral_")), LOST_GESTRALS)
    out["JOURNALS"] = (values["Journals"], JOURNALS)
    out["ALL_SONGS"] = (values["MusicRecords"], RECORDS)
    for level in (33, 66, 99):
        out["LEVEL_%d" % level] = (values["HighestLevel"], level)
    return out
