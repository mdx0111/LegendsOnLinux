# SPDX-License-Identifier: MIT

import base64
import http.client
import io
import json
import threading
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from legends_on_linux import cloud_saves, config as C, saves
from legends_on_linux.util import LolError


class AddOnlyImports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / saves.SCID
        self.root.mkdir()
        self.staged = Path(temp.name) / "staged"
        self.staged.mkdir()
        idle = patch.object(saves.prefix, "require_prefix_idle")
        idle.start()
        self.addCleanup(idle.stop)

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

    def test_interruption_rolls_back_containers_already_published(self):
        previous = self.container(self.root, "minecraftWorlds/local/levelname.txt", b"Local")
        self.container(self.staged, "minecraftWorlds/cloud/levelname.txt", b"Cloud")
        self.container(self.staged, "minecraftWorlds/cloud/level.dat", b"Data")
        publish = saves._rename_new

        def interrupt_after_rename(source, target):
            publish(source, target)
            raise KeyboardInterrupt()

        with patch.object(saves, "_rename_new", side_effect=interrupt_after_rename):
            with self.assertRaises(KeyboardInterrupt):
                saves._install_staged(self.root, self.staged)
        self.assertEqual(list(self.root.iterdir()), [previous])
        self.assertEqual((previous / "blob_0").read_bytes(), b"Local")
        self.assertFalse(saves._journal_path(self.root).exists())

    def test_restart_recovers_only_directories_owned_by_the_journal(self):
        previous = self.container(self.root, "minecraftWorlds/local/levelname.txt", b"Local")
        incoming = self.container(self.staged, "minecraftWorlds/cloud/levelname.txt", b"Cloud")
        status = incoming.stat()
        journal = saves._journal_path(self.root)
        journal.write_text(json.dumps({
            incoming.name: [status.st_dev + 1, status.st_ino],
            previous.name: [status.st_dev + 1, status.st_ino],
        }))
        saves._rename_new(incoming, self.root / incoming.name)

        with patch.object(saves, "prefix_ready", return_value=True), \
             patch.object(saves.prefix, "saves_dir", return_value=self.root.parent):
            saves.recover_pending_import()

        self.assertFalse(journal.exists())
        self.assertEqual(list(self.root.iterdir()), [previous])
        self.assertEqual((previous / "blob_0").read_bytes(), b"Local")

    def test_unready_prefix_refuses_both_entry_points_without_creating_folders(self):
        missing = self.root.parent / "not-created"
        with patch.object(C, "PFX", missing), patch.object(saves.prefix, "saves_dir", return_value=missing / "saves"):
            with self.assertRaisesRegex(LolError, "Set up"):
                saves.prepare_xbox_import()
            with self.assertRaisesRegex(LolError, "Set up"):
                with saves._transfer_directory():
                    self.fail("unready prefix accepted")
        self.assertFalse(missing.exists())

    def test_windows_import_preserves_local_settings(self):
        previous = self.container(self.root, "minecraftpe/options.txt", b"Local")
        xml = self.root.parent / "windows.xml"
        document = ET.Element("XbConnectedStorageSpace")
        containers = ET.SubElement(ET.SubElement(document, "Data"), "Containers")
        for path, data in (("minecraftpe/options.txt", b"Remote"),
                           ("minecraftWorlds/new/levelname.txt", b"New campaign")):
            name = base64.urlsafe_b64encode(path.encode()).decode().rstrip("=")
            row = ET.SubElement(containers, "Container", name=name)
            blob = ET.SubElement(ET.SubElement(row, "Blobs"), "Blob", name="blob_0")
            blob.text = base64.b64encode(data).decode()
        ET.ElementTree(document).write(xml, encoding="utf-8")

        count, backup = saves.import_windows(self.root, xml)

        self.assertEqual(count, 1)
        self.assertEqual((previous / "blob_0").read_bytes(), b"Local")
        self.assertEqual((backup / self.root.name / previous.name / "blob_0").read_bytes(), b"Local")
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_combined_quota_refuses_import_before_writing(self):
        previous = self.container(self.root, "minecraftWorlds/local/levelname.txt", b"Local")
        self.container(self.staged, "minecraftWorlds/cloud/levelname.txt", b"Cloud")
        with patch.object(saves, "SAVE_QUOTA", 9):
            with self.assertRaisesRegex(LolError, "save quota"):
                saves._install_staged(self.root, self.staged)
        self.assertEqual(list(self.root.iterdir()), [previous])
        self.assertFalse(saves._journal_path(self.root).exists())
        with patch.object(saves, "SAVE_QUOTA", 10):
            saves._install_staged(self.root, self.staged)
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_xbox_shared_data_only_imports_new_containers(self):
        previous = self.container(self.root, "minecraftpe/options.txt", b"Keep local options")
        preview = tempfile.TemporaryDirectory(dir=self.root.parent)
        self.addCleanup(preview.cleanup)
        snapshot = Path(preview.name) / "snapshot"
        snapshot.mkdir()
        matching = self.container(snapshot, "minecraftpe/options.txt", b"Cloud options")
        new = self.container(snapshot, "minecraftpe/new.txt", b"New cloud data")
        listing = [{"fileName": entry.name + ",savedgame"} for entry in (matching, new)]

        choice, = saves._xbox_save_choices(snapshot, listing, self.root)
        self.assertEqual(choice.name, "Other Xbox data")
        self.assertFalse(choice.conflicts)
        self.assertEqual(choice.containers, (new.name,))
        with patch.object(saves, "prefix_ready", return_value=True), \
             patch.object(saves.prefix, "saves_dir", return_value=self.root.parent):
            count, backup = saves.import_xbox_selection(preview, [choice])

        self.assertEqual(count, 1)
        self.assertIsNotNone(backup)
        self.assertEqual((previous / "blob_0").read_bytes(), b"Keep local options")
        self.assertEqual((self.root / new.name / "blob_0").read_bytes(), b"New cloud data")
        choice, = saves._xbox_save_choices(self.root, listing, self.root)
        self.assertTrue(choice.conflicts)
        self.assertEqual(choice.containers, ())

    def test_picker_marks_existing_world_unavailable(self):
        self.container(self.root, "minecraftWorlds/shared/db/old.ldb", b"local")
        existing = self.container(self.staged, "minecraftWorlds/shared/levelname.txt", b"Existing")
        new = self.container(self.staged, "minecraftWorlds/new/levelname.txt", b"New")
        listing = [{"fileName": entry.name + ",savedgame"} for entry in (existing, new)]

        choices = saves._xbox_save_choices(self.staged, listing, self.root)

        self.assertEqual([(choice.name, choice.conflicts) for choice in choices],
                         [("Existing", True), ("New", False)])


class CloudDownloadTests(unittest.TestCase):
    def test_http_exceptions_are_launcher_errors(self):
        payload = {"xbl_xuid": "1", "xbl_uhs": "test", "xbl_token": "test"}
        for error in (http.client.IncompleteRead(b"partial"), http.client.BadStatusLine("bad")):
            with self.subTest(error=type(error).__name__), patch.object(cloud_saves.auth, "preauth"), \
                 patch.object(cloud_saves.auth, "_read_preauth", return_value=payload), \
                 patch.object(cloud_saves.urllib.request, "build_opener") as build:
                build.return_value.open.side_effect = error
                with self.assertRaisesRegex(LolError, "Could not complete"):
                    cloud_saves.download_to(Path("."))

    def test_cancellation_is_checked_between_response_chunks(self):
        cancel = threading.Event()
        payload = {"xbl_xuid": "1", "xbl_uhs": "test", "xbl_token": "test"}

        class Response(io.BytesIO):
            def read1(self, limit):
                cancel.set()
                return super().read1(limit)

        with patch.object(cloud_saves.auth, "preauth"), \
             patch.object(cloud_saves.auth, "_read_preauth", return_value=payload), \
             patch.object(cloud_saves.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = Response(b"partial")
            with self.assertRaises(cloud_saves.DownloadCancelled):
                cloud_saves.download_to(Path("."), cancel=cancel)
            build.return_value.open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
