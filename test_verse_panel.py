import json
import pathlib
import tempfile
import unittest
import unittest.mock

import verse_panel as vp


class Tests(unittest.TestCase):
    def test_paths_stay_inside_the_plugin_folder(self):
        for path in ("imgs/plugin.png", "profiles/a b.png"):
            self.assertTrue(vp.is_inside(path), path)
        for path in ("", "../secret", "a/../../b", "..\\x", "C:/x", "/etc/passwd"):
            self.assertFalse(vp.is_inside(path), path)

    def test_only_this_page_may_drive_the_deck(self):
        self.assertTrue(vp.is_trusted({"host": "localhost:8420", "origin": "http://localhost:8420"}))
        self.assertTrue(vp.is_trusted({"host": "192.168.1.20:8420"}))
        self.assertFalse(vp.is_trusted({"host": "localhost:8420", "origin": "http://evil.example"}))
        self.assertFalse(vp.is_trusted({"host": "evil.example"}))
        self.assertFalse(vp.is_trusted({}))

    def test_only_home_addresses(self):
        for address in ("127.0.0.1", "192.168.1.5", "::ffff:10.0.0.5", "fe80::1%3"):
            self.assertTrue(vp.is_home(address), address)
        for address in ("8.8.8.8", "172.32.0.1", "::ffff:8.8.8.8"):
            self.assertFalse(vp.is_home(address), address)

    def test_offered_addresses_are_on_a_home_network(self):
        names = ("pc", [], ["127.0.1.1", "192.168.1.20", "169.254.7.7", "100.64.0.9", "10.0.0.4", "192.168.1.20"])
        with unittest.mock.patch.object(vp.socket, "gethostbyname_ex", return_value=names), \
                unittest.mock.patch.object(vp.socket, "socket") as probe:
            probe.return_value.__enter__.return_value.getsockname.return_value = ("10.0.0.4", 1)
            self.assertEqual(vp.home_addresses(), ["10.0.0.4", "192.168.1.20"])

    def test_five_wrong_codes_pause_pairing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "paired.json"
            pairing = vp.Pairing(path)
            self.assertEqual(pairing.redeem(pairing.code), 204)
            self.assertTrue(pairing.knows({"cookie": f"a=b; {vp.COOKIE}={json.loads(path.read_text())}"}))
            self.assertFalse(pairing.knows({"cookie": f"{vp.COOKIE}=wrong"}))
            for _ in range(5):
                self.assertEqual(pairing.redeem("wrong"), 401)
            self.assertEqual(pairing.redeem(pairing.code), 429)

    def test_page_folder_spellings(self):
        self.assertEqual(vp.page_uuid("3MW1D80I109RT5RMRTBELFI6HOZ"), "1dbe16a0-1208-13be-9776-df56eabe468e")
        self.assertIsNone(vp.page_uuid("Images"))

    def test_slot_keys_read_back(self):
        for controller, column, row, grid in (("Keypad", 8, 3, 0), ("Encoder", 5, 0, 0), ("Encoder", 1, 1, 2)):
            key = vp.slot_key(controller, column, row, grid)
            self.assertEqual(vp.parse_slot_key(key, grid), (controller, column, row))
        self.assertIsNone(vp.parse_slot_key("k:x", 0))

    def test_websocket_masking(self):
        self.assertEqual(vp.unmask(vp.unmask(b"Star Citizen", b"abcd"), b"abcd"), b"Star Citizen")
        self.assertEqual(vp.unmask(b"", b"abcd"), b"")


if __name__ == "__main__":
    unittest.main()
