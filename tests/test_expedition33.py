"""The Expedition 33 reader, on small saves built here in the game's own layout."""
import struct
import unittest

from achtrack import readers

STATUS = "E_QuestStatus::NewEnumerator"


def text(s):
    raw = s.encode() + b"\0"
    return struct.pack("<i", len(raw)) + raw


def kind(name, *parts):
    return text(name) + struct.pack("<i", len(parts)) + b"".join(parts)


def prop(name, type_, body, flags=0):
    return text(name) + type_ + struct.pack("<iB", len(body), flags) + body


def table(name, value_type, pairs):
    body = struct.pack("<ii", 0, len(pairs)) + b"".join(text(k) + v for k, v in pairs.items())
    return prop(name, kind("MapProperty", kind("NameProperty"), value_type), body)


INT, STRUCT, END = kind("IntProperty"), kind("StructProperty", kind("S_Thing")), text("None")
GUID = "0123456789ABCDEF" * 2


def save(quests, level=12, lumina=3, items=()):
    objectives = {q: prop("Skipped", STRUCT, b"\1\2\3", 0x08)
                  + table(f"ObjectivesStatus_8_{GUID}", kind("ByteProperty", kind("E_QuestStatus")),
                          {o: text(STATUS + str(n)) for o, n in states.items()}) + END
                  for q, states in quests.items()}
    person = (prop(f"CurrentLevel_49_{GUID}", INT, struct.pack("<i", level))
              + prop(f"LuminaFromConsumables_210_{GUID}", INT, struct.pack("<i", lumina)) + END)
    return (b"GVAS" + struct.pack("<iii", 3, 522, 1012) + b"\5\0\4\0\4\0" + b"\0" * 4 + text("branch")
            + struct.pack("<ii", 3, 0)
            + text("/Game/Gameplay/Save/SaveObjects/BP_SaveGameObject_V5.BP_SaveGameObject_V5_C") + b"\0"
            + table("CharactersCollection", STRUCT, {"Lune": person})
            + table("InventoryItems", INT, {i: struct.pack("<i", 1) for i in items})
            + table("QuestStatuses", STRUCT, objectives)
            + prop("Padding", kind("StrProperty"), text("x" * 2000)) + END)


class Expedition33(unittest.TestCase):
    def setUp(self):
        self.reader = readers.Reader(readers.BUILTIN_DIR / "clair_obscur_expedition_33_reader.py")

    def rules(self, data):
        self.assertTrue(self.reader.can_read("EXPEDITION_0.sav", data))
        return self.reader.rules(self.reader.read("EXPEDITION_0.sav", data))

    def test_only_finished_places_count(self):
        out = self.rules(save({"Main_GoldenPath": {"1_LumiereBeginning": 2, "2_SpringMeadow": 1, "3_Goblu": 0},
                               "Quests_LumiereAct1": {"DefeatMime": 2}}))
        self.assertIs(out["LUMIERE"], True)
        self.assertIs(out["SPRING_MEADOWS"], False)     # in progress is not finished
        self.assertIs(out["FLYING_WATERS"], False)
        self.assertIs(out["LUMIERE_MIME"], True)

    def test_counts(self):
        out = self.rules(save({"Main_GoldenPath": {"1_LumiereBeginning": 1},
                               "Bonus_LostGestrals": {"FindLostGestral_1": 2, "FindLostGestral_2": 0}},
                              level=40, lumina=0, items=("Journal_Exp81", "MusicRecord_2", "MusicRecord_19")))
        self.assertEqual(out["LEVEL_33"], (40, 33))
        self.assertEqual(out["LOST_GESTRALS"], (1, 9))
        self.assertEqual(out["JOURNALS"], (1, 49))
        self.assertEqual(out["ALL_SONGS"], (2, 33))
        self.assertIs(out["FIRST_LUMINA_POINT"], False)

    def test_other_and_damaged_files(self):
        whole = save({"Main_GoldenPath": {"1_LumiereBeginning": 2}})
        self.assertFalse(self.reader.can_read("EXPEDITION_0_2026_12_26_13_22_25.sav", whole))    # an older copy
        self.assertFalse(self.reader.can_read("EXPEDITION_0.sav", whole.replace(b"BP_SaveGameObject", b"BP_SomethingElse_")))
        with self.assertRaises(readers.ReaderProblem):
            self.reader.read("EXPEDITION_0.sav", whole[:-1500])


if __name__ == "__main__":
    unittest.main()
