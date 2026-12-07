import unittest
from unittest.mock import patch
from pathlib import Path

from storybox import cloud_sync


class CloudURLTests(unittest.TestCase):
    def test_accepts_trusted_solufy_https_url(self):
        url = "https://admin.solufy.in/api/test"
        self.assertEqual(cloud_sync._check_cloud_url(url), url)

    def test_rejects_untrusted_urls(self):
        urls = (
            "http://admin.solufy.in/api/test",
            "https://example.com/api/test",
            "https://admin.solufy.in:444/api/test",
            "https://user@admin.solufy.in/api/test",
            "https://admin.solufy.in/api/test#fragment",
            "https://admin.solufy.in:invalid/api/test",
        )
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    cloud_sync._check_cloud_url(url)

    def test_rejects_missing_url(self):
        with self.assertRaises(ValueError):
            cloud_sync._check_cloud_url(None)


class CloudAcknowledgementTests(unittest.TestCase):
    def test_acknowledgement_matches_postman_request(self):
        with patch.object(cloud_sync, "_request_json") as request:
            cloud_sync._acknowledge(23, "test-token", [176, 177])

        request.assert_called_once_with(
            "https://admin.solufy.in/api/boxes/23/device/sync/status",
            method="POST",
            payload={
                "sync_status": "syncing",
                "stories": [
                    {"id": 176, "status": "installed"},
                    {"id": 177, "status": "installed"},
                ],
            },
            token="test-token",
        )

    def test_empty_story_list_does_not_send_acknowledgement(self):
        with patch.object(cloud_sync, "_request_json") as request:
            cloud_sync._acknowledge(23, "test-token", [])

        request.assert_not_called()


class CloudManifestValidationTests(unittest.TestCase):
    def setUp(self):
        self.story = {
            "id": 176,
            "title": "Test Story",
            "version": 1,
            "tree_url": "https://admin.solufy.in/api/tree",
            "files": [{
                "path": "audio/story.mp3",
                "download_url": "https://admin.solufy.in/api/audio/story.mp3",
                "size_bytes": 100,
                "sha256": "a" * 64,
            }],
        }
        self.manifest = {
            "sync_version": 3,
            "stories": [self.story],
            "deleted_story_ids": [],
        }

    def test_rejects_invalid_sync_versions_before_download(self):
        from storybox import local_api

        for version in (True, -1, "3"):
            manifest = dict(self.manifest, sync_version=version)
            with self.subTest(version=version):
                with patch.object(cloud_sync, "_download_tree") as download:
                    with self.assertRaises(ValueError):
                        cloud_sync._build_payload(manifest, "token", local_api)
                    download.assert_not_called()

    def test_rejects_untrusted_audio_url_before_download(self):
        from storybox import local_api

        story = dict(self.story)
        story["files"] = [dict(self.story["files"][0])]
        story["files"][0]["download_url"] = "https://evil.example/audio.mp3"
        manifest = dict(self.manifest, stories=[story])

        with patch.object(cloud_sync, "_download_tree") as download:
            with self.assertRaises(ValueError):
                cloud_sync._build_payload(manifest, "token", local_api)
            download.assert_not_called()

    def test_rejects_untrusted_tree_url_before_download(self):
        from storybox import local_api

        story = dict(self.story, tree_url="https://evil.example/tree")
        manifest = dict(self.manifest, stories=[story])

        with patch.object(cloud_sync, "_download_tree") as download:
            with self.assertRaises(ValueError):
                cloud_sync._build_payload(manifest, "token", local_api)
            download.assert_not_called()




    def test_rejects_invalid_story_id_before_download(self):
        from storybox import local_api

        story = dict(self.story, id="../176")
        manifest = dict(self.manifest, stories=[story])

        with patch.object(cloud_sync, "_download_tree") as download:
            with self.assertRaises(Exception):
                cloud_sync._build_payload(manifest, "token", local_api)
            download.assert_not_called()

    def test_rejects_unsafe_file_path_before_download(self):
        from storybox import local_api

        story = dict(self.story)
        story["files"] = [dict(self.story["files"][0])]
        story["files"][0]["path"] = "../outside.mp3"
        manifest = dict(self.manifest, stories=[story])

        with patch.object(cloud_sync, "_download_tree") as download:
            with self.assertRaises(Exception):
                cloud_sync._build_payload(manifest, "token", local_api)
            download.assert_not_called()

    def test_rejects_duplicate_story_ids_before_download(self):
        from storybox import local_api

        manifest = dict(self.manifest, stories=[self.story, dict(self.story)])

        with patch.object(cloud_sync, "_download_tree") as download:
            with self.assertRaises(Exception):
                cloud_sync._build_payload(manifest, "token", local_api)
            download.assert_not_called()

    def test_rejects_invalid_deleted_story_id_before_download(self):
        from storybox import local_api

        manifest = dict(self.manifest, deleted_story_ids=["../invalid"])

        with patch.object(cloud_sync, "_download_tree") as download:
            with self.assertRaises(Exception):
                cloud_sync._build_payload(manifest, "token", local_api)
            download.assert_not_called()


    def test_builds_payload_for_changed_story(self):
        from storybox import local_api

        tree = {
            "rootNodeId": "root",
            "nodes": {
                "root": {"id": "root", "choices": []},
            },
        }

        with patch.object(
            local_api, "read_json", return_value={"stories": []}
        ), patch.object(
            cloud_sync, "_download_tree", return_value=tree
        ) as download, patch.object(
            cloud_sync, "_story_is_unchanged", return_value=False
        ):
            payload, changed_ids = cloud_sync._build_payload(
                self.manifest, "test-token", local_api
            )

        self.assertEqual(payload["sync_version"], 3)
        self.assertEqual(len(payload["stories"]), 1)
        self.assertEqual(payload["stories"][0]["id"], 176)
        self.assertEqual(payload["stories"][0]["tree"], tree)
        self.assertEqual(changed_ids, [176])
        download.assert_called_once_with(
            "https://admin.solufy.in/api/tree", "test-token"
        )

    def test_omits_story_when_already_unchanged(self):
        from storybox import local_api

        tree = {
            "rootNodeId": "root",
            "nodes": {
                "root": {"id": "root", "choices": []},
            },
        }

        with patch.object(
            local_api, "read_json", return_value={"stories": []}
        ), patch.object(
            cloud_sync, "_download_tree", return_value=tree
        ), patch.object(
            cloud_sync, "_story_is_unchanged", return_value=True
        ):
            payload, changed_ids = cloud_sync._build_payload(
                self.manifest, "test-token", local_api
            )

        self.assertEqual(payload["stories"], [])
        self.assertEqual(payload["deleted_story_ids"], [])
        self.assertEqual(changed_ids, [])


class UnchangedStoryTests(unittest.TestCase):
    def test_matches_tree_and_file_contents(self):
        import hashlib
        import json
        import tempfile

        tree = {
            "rootNodeId": "root",
            "nodes": {"root": {"id": "root", "choices": []}},
        }
        audio = b"test audio content"
        digest = hashlib.sha256(audio).hexdigest()

        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary)
            story_dir = library / "176"
            story_dir.mkdir()

            (story_dir / "tree.json").write_text(
                json.dumps(tree), encoding="utf-8"
            )
            (story_dir / "audio").mkdir()
            (story_dir / "audio/story.mp3").write_bytes(audio)

            files = [{
                "path": "audio/story.mp3",
                "size_bytes": len(audio),
                "sha256": digest,
            }]
            story = {"id": 176, "version": 1, "files": files}
            old_story = {"id": 176, "version": 1, "files": files}

            self.assertTrue(
                cloud_sync._story_is_unchanged(
                    story, old_story, library, tree
                )
            )

            (story_dir / "audio/story.mp3").write_bytes(b"changed")
            self.assertFalse(
                cloud_sync._story_is_unchanged(
                    story, old_story, library, tree
                )
            )


if __name__ == "__main__":
    unittest.main()
