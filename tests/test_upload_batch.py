import io
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from queue import Empty
from unittest.mock import patch

import app as app_module


class UploadBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_database_path = app_module.DATABASE_PATH
        app_module.DATABASE_PATH = Path(self.temp_dir.name) / "test.sqlite"
        shutil.copy2(
            app_module.BASE_DIR / "sql" / "soundroom_empty.sqlite",
            app_module.DATABASE_PATH,
        )
        app_module.COPYRIGHT_CHECK_STOP.clear()
        self.clear_copyright_queue()
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

        with app_module.closing(app_module.open_database()) as connection:
            cursor = connection.execute(
                'INSERT INTO "User" ("username", "email", "password", "verifiedEmail") '
                "VALUES (?, ?, ?, 1)",
                ("upload_tester", "upload@example.test", "not-used"),
            )
            self.user_id = cursor.lastrowid
            self.category_id = connection.execute(
                'SELECT "categoryID" FROM "Category" ORDER BY "categoryID" LIMIT 1'
            ).fetchone()["categoryID"]
            connection.commit()

        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id
            session["username"] = "upload_tester"
            session["csrf_token"] = "test-csrf-token"

    def tearDown(self):
        app_module.COPYRIGHT_CHECK_STOP.set()
        self.clear_copyright_queue()
        app_module.DATABASE_PATH = self.original_database_path
        app_module.app.config["TESTING"] = False
        self.temp_dir.cleanup()

    @staticmethod
    def clear_copyright_queue():
        while True:
            try:
                app_module.COPYRIGHT_CHECK_QUEUE.get_nowait()
                app_module.COPYRIGHT_CHECK_QUEUE.task_done()
            except Empty:
                break

    def upload_form_data(self, files):
        return {
            "sound_files": files,
            "file_titles": ["First title", "Second title"][: len(files)],
            "categoryID": str(self.category_id),
            "licenseType": "CC0 1.0",
            "tags": "rain, ambient",
            "description": "Shared description",
            "csrf_token": "test-csrf-token",
        }

    def create_sound_owned_by_another_user(self):
        files = [(io.BytesIO(b"sample audio"), "sample.wav")]
        with patch.object(
            app_module, "extract_audio_metadata", return_value=(1.0, 44100, 1, 16)
        ):
            response = self.client.post(
                "/upload",
                data=self.upload_form_data(files),
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 302)

        with app_module.closing(app_module.open_database()) as connection:
            owner_cursor = connection.execute(
                'INSERT INTO "User" ("username", "email", "password", "verifiedEmail") '
                "VALUES (?, ?, ?, 1)",
                ("another_uploader", "another@example.test", "not-used"),
            )
            sound_id = connection.execute(
                'SELECT "soundID" FROM "Sound"'
            ).fetchone()["soundID"]
            connection.execute(
                'UPDATE "Sound" SET "userID" = ? WHERE "soundID" = ?',
                (owner_cursor.lastrowid, sound_id),
            )
            connection.commit()
        return sound_id

    def test_homepage_shows_a_random_sound_below_the_upload_panel(self):
        random_sound = {
            "id": 14,
            "title": "Forest ambience",
            "username": "field_recorder",
            "duration": "0:42",
            "uploaded": "2026-12-01",
            "category": "Ambience",
            "audio_url": "/files/14",
            "downloads": 12,
            "previews": 34,
            "tags": "forest, field recording",
        }
        with patch.object(
            app_module,
            "get_sounds",
            side_effect=[[random_sound], []],
        ) as get_sounds:
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Forest ambience", response.data)
        self.assertIn(b'class="sound-card random-sound-card"', response.data)
        self.assertIn(b"12 downloads", response.data)
        self.assertIn(b"forest", response.data)
        self.assertIn(b'class="sound-meta random-sound-uploaded">2026-12-01</div>', response.data)
        self.assertLess(
            response.data.index(b"Have a sound to share?"),
            response.data.index(b"Random sound"),
        )
        get_sounds.assert_any_call(sort="random", limit=1)
        get_sounds.assert_any_call(limit=app_module.HOME_SOUNDS_LIMIT)

    def test_wsgi_request_starts_the_copyright_worker(self):
        app_module.app.config["TESTING"] = False
        try:
            with patch.object(app_module, "start_copyright_check_worker") as start_worker:
                response = self.client.get("/")
        finally:
            app_module.app.config["TESTING"] = True

        self.assertEqual(response.status_code, 200)
        start_worker.assert_called_once()

    def test_administrator_can_delete_another_users_sound_from_details(self):
        sound_id = self.create_sound_owned_by_another_user()

        with patch.object(app_module, "is_administrator", return_value=True):
            detail_response = self.client.get(f"/sounds/{sound_id}")
            self.assertEqual(detail_response.status_code, 200)
            self.assertIn(b"Delete sound", detail_response.data)

            response = self.client.post(
                f"/sounds/{sound_id}/delete",
                data={"csrf_token": "test-csrf-token"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/sounds"))
        with app_module.closing(app_module.open_database()) as connection:
            sound = connection.execute(
                'SELECT 1 FROM "Sound" WHERE "soundID" = ?',
                (sound_id,),
            ).fetchone()
        self.assertIsNone(sound)

    def test_non_administrator_cannot_delete_another_users_sound(self):
        sound_id = self.create_sound_owned_by_another_user()

        with patch.object(app_module, "is_administrator", return_value=False):
            detail_response = self.client.get(f"/sounds/{sound_id}")
            self.assertEqual(detail_response.status_code, 200)
            self.assertNotIn(b"Delete sound", detail_response.data)

            response = self.client.post(
                f"/sounds/{sound_id}/delete",
                data={"csrf_token": "test-csrf-token"},
            )

        self.assertEqual(response.status_code, 404)
        with app_module.closing(app_module.open_database()) as connection:
            sound = connection.execute(
                'SELECT 1 FROM "Sound" WHERE "soundID" = ?',
                (sound_id,),
            ).fetchone()
        self.assertIsNotNone(sound)

    def test_batch_upload_saves_sounds_tags_and_queued_checks(self):
        files = [
            (io.BytesIO(b"first audio"), "first.wav"),
            (io.BytesIO(b"second audio"), "second.wav"),
        ]
        with patch.object(
            app_module, "extract_audio_metadata", return_value=(1.0, 44100, 1, 16)
        ):
            response = self.client.post(
                "/upload", data=self.upload_form_data(files), content_type="multipart/form-data"
            )

        self.assertEqual(response.status_code, 302)
        with app_module.closing(app_module.open_database()) as connection:
            sounds = connection.execute(
                'SELECT "soundID", "title", "copyrightStatus" '
                'FROM "Sound" ORDER BY "soundID"'
            ).fetchall()
            tag_link_count = connection.execute(
                'SELECT COUNT(*) FROM "Sound_Tag"'
            ).fetchone()[0]

        self.assertEqual([sound["title"] for sound in sounds], ["First title", "Second title"])
        self.assertEqual([sound["copyrightStatus"] for sound in sounds], [2, 2])
        self.assertEqual(app_module.COPYRIGHT_CHECK_QUEUE.qsize(), 2)
        self.assertEqual(tag_link_count, 4)

        processed_sound_ids = []
        checks_complete = threading.Event()

        def finish_check(sound_id):
            processed_sound_ids.append(sound_id)
            if len(processed_sound_ids) == 2:
                checks_complete.set()

        app_module.COPYRIGHT_CHECK_STOP.clear()
        try:
            with patch.object(app_module, "check_sound_copyright", side_effect=finish_check):
                app_module.start_copyright_check_worker()
                self.assertTrue(checks_complete.wait(3))
        finally:
            app_module.COPYRIGHT_CHECK_STOP.set()
            worker = app_module.COPYRIGHT_CHECK_THREAD
            if worker:
                worker.join(3)

        self.assertFalse(worker.is_alive())
        self.assertCountEqual(
            processed_sound_ids, [sound["soundID"] for sound in sounds]
        )
        self.assertEqual(app_module.COPYRIGHT_CHECK_QUEUE.qsize(), 0)

    def test_invalid_file_prevents_every_sound_from_being_saved(self):
        files = [
            (io.BytesIO(b"valid audio"), "first.wav"),
            (io.BytesIO(b"unsupported"), "notes.txt"),
        ]
        with patch.object(
            app_module, "extract_audio_metadata", return_value=(1.0, 44100, 1, 16)
        ):
            response = self.client.post(
                "/upload", data=self.upload_form_data(files), content_type="multipart/form-data"
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Nothing was uploaded", response.data)
        with app_module.closing(app_module.open_database()) as connection:
            sound_count = connection.execute(
                'SELECT COUNT(*) FROM "Sound"'
            ).fetchone()[0]

        self.assertEqual(sound_count, 0)
        self.assertEqual(app_module.COPYRIGHT_CHECK_QUEUE.qsize(), 0)

    def test_existing_single_file_form_remains_supported(self):
        data = {
            "sound_file": (io.BytesIO(b"single audio"), "single.wav"),
            "title": "Single upload",
            "categoryID": str(self.category_id),
            "licenseType": "CC0 1.0",
            "csrf_token": "test-csrf-token",
        }
        with patch.object(
            app_module, "extract_audio_metadata", return_value=(1.0, 44100, 1, 16)
        ):
            response = self.client.post(
                "/upload", data=data, content_type="multipart/form-data"
            )

        self.assertEqual(response.status_code, 302)
        with app_module.closing(app_module.open_database()) as connection:
            title = connection.execute(
                'SELECT "title" FROM "Sound"'
            ).fetchone()["title"]
        self.assertEqual(title, "Single upload")

    def test_combined_size_limit_prevents_database_writes(self):
        files = [(io.BytesIO(b"sixteen"), "first.wav")]
        with patch.object(app_module, "MAX_UPLOAD_BATCH_BYTES", 5), patch.object(
            app_module, "extract_audio_metadata", return_value=(1.0, 44100, 1, 16)
        ):
            response = self.client.post(
                "/upload", data=self.upload_form_data(files), content_type="multipart/form-data"
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"combined limit", response.data)
        with app_module.closing(app_module.open_database()) as connection:
            sound_count = connection.execute(
                'SELECT COUNT(*) FROM "Sound"'
            ).fetchone()[0]

        self.assertEqual(sound_count, 0)

    def test_file_count_limit_prevents_database_writes(self):
        files = [
            (io.BytesIO(b"first"), "first.wav"),
            (io.BytesIO(b"second"), "second.wav"),
        ]
        with patch.object(app_module, "MAX_UPLOAD_FILES", 1):
            response = self.client.post(
                "/upload", data=self.upload_form_data(files), content_type="multipart/form-data"
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Choose no more than 1 file", response.data)
        with app_module.closing(app_module.open_database()) as connection:
            sound_count = connection.execute(
                'SELECT COUNT(*) FROM "Sound"'
            ).fetchone()[0]

        self.assertEqual(sound_count, 0)

    def test_request_size_limit_returns_upload_guidance(self):
        original_limit = app_module.app.config["MAX_CONTENT_LENGTH"]
        app_module.app.config["MAX_CONTENT_LENGTH"] = 100
        try:
            response = self.client.post(
                "/upload",
                data=self.upload_form_data([(io.BytesIO(b"audio data"), "sound.wav")]),
                content_type="multipart/form-data",
            )
        finally:
            app_module.app.config["MAX_CONTENT_LENGTH"] = original_limit

        self.assertEqual(response.status_code, 413)
        self.assertIn(b"50 MiB upload limit", response.data)


if __name__ == "__main__":
    unittest.main()
