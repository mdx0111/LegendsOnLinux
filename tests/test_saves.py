# SPDX-License-Identifier: MIT

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from legends_on_linux import saves
from legends_on_linux.util import LolError


class AddOnlyImports(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp) / saves.SCID
        self.root.mkdir()
        self.staged = Path(temp) / "staged"
        self.staged.mkdir()
        self.enterContext(patch.object(saves.prefix, "require_prefix_idle"))

    def container(self, parent, path, data, *, display=True):
        name = base64.urlsafe_b64encode(path.encode()).decode().rstrip("=")
        container = parent / name
        container.mkdir()
        (container / "blob_0").write_bytes(data)
        if display:
            (container / "~displayname").write_text(path, encoding="utf-8")
        return container

    def test_same_campaign_cannot_be_replaced_even_with_different_containers(self):
        previous = self.container(self.root, "minecraftWorlds/world1/db/old.ldb", b"local", display=False)
        self.container(self.staged, "rollingSaves/0/world1/db/new.ldb", b"cloud")
        self.container(self.staged, "minecraftWorlds/world2/levelname.txt", b"Another campaign")

        with self.assertRaisesRegex(LolError, "already on this PC"):
            saves._install_staged(self.root, self.staged)

        self.assertEqual(list(self.root.iterdir()), [previous])
        self.assertEqual((previous / "blob_0").read_bytes(), b"local")

    def test_same_container_cannot_be_replaced(self):
        path = "minecraftpe/options.txt"
        previous = self.container(self.root, path, b"local")
        self.container(self.staged, path, b"cloud")
        with self.assertRaises(LolError):
            saves._install_staged(self.root, self.staged)
        self.assertEqual((previous / "blob_0").read_bytes(), b"local")

    def test_new_campaign_keeps_existing_save_and_creates_sibling_backup(self):
        previous = self.container(self.root, "minecraftWorlds/local/levelname.txt", b"Local")
        incoming = self.container(self.staged, "minecraftWorlds/cloud/levelname.txt", b"Cloud")
        original_inode = previous.stat().st_ino

        backup = saves._install_staged(self.root, self.staged)

        self.assertEqual(backup.parent, self.root.parent)
        self.assertEqual(previous.stat().st_ino, original_inode)
        self.assertEqual((previous / "blob_0").read_bytes(), b"Local")
        self.assertEqual((self.root / incoming.name / "blob_0").read_bytes(), b"Cloud")
        self.assertEqual((backup / self.root.name / previous.name / "blob_0").read_bytes(), b"Local")

    def test_failed_install_rolls_back_new_containers_only(self):
        previous = self.container(self.root, "minecraftWorlds/local/levelname.txt", b"Local")
        self.container(self.staged, "minecraftWorlds/cloud/levelname.txt", b"Cloud")
        with patch.object(saves.os, "link", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                saves._install_staged(self.root, self.staged)
        self.assertEqual(list(self.root.iterdir()), [previous])
        self.assertEqual((previous / "blob_0").read_bytes(), b"Local")

    def test_picker_marks_existing_world_unavailable(self):
        self.container(self.root, "minecraftWorlds/shared/db/old.ldb", b"local")
        existing = self.container(self.staged, "minecraftWorlds/shared/levelname.txt", b"Existing")
        new = self.container(self.staged, "minecraftWorlds/new/levelname.txt", b"New")
        listing = [{"fileName": entry.name + ",savedgame"} for entry in (existing, new)]

        choices = saves._xbox_save_choices(self.staged, listing, self.root)

        self.assertEqual([(choice.name, choice.conflicts) for choice in choices],
                         [("Existing", True), ("New", False)])


if __name__ == "__main__":
    unittest.main()
