"""On-demand synchronization with the Solufy cloud."""

import hashlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit


API_BASE = "https://admin.solufy.in/api"
EXPECTED_ORIGIN = ("https", "admin.solufy.in", 443)
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

CLOUD_SYNC_LOCK = threading.Lock()
CLOUD_SYNC_THREAD = None
CLOUD_SYNC_STATUS = {
    "sync_status": "idle",
    "message": None,
}


def _set_status(status, message=None, **extra):
    global CLOUD_SYNC_STATUS
    with CLOUD_SYNC_LOCK:
        CLOUD_SYNC_STATUS = {
            "sync_status": status,
            "message": message,
            **extra,
        }


def get_cloud_sync_status():
    with CLOUD_SYNC_LOCK:
        return dict(CLOUD_SYNC_STATUS)


def _credential_path():
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        candidate = Path(directory) / "cloud-sync.json"
        if candidate.is_file():
            return candidate
    return Path("/etc/storybox/cloud-sync.json")


def _load_credentials():
    path = _credential_path()
    config = json.loads(path.read_text(encoding="utf-8"))

    email = config.get("email")
    password = config.get("password")
    box_id = config.get("box_id")

    if (
        not isinstance(email, str) or not email
        or not isinstance(password, str) or not password
        or isinstance(box_id, bool) or not isinstance(box_id, int)
        or box_id <= 0
    ):
        raise ValueError("Cloud credentials configuration is incomplete")

    return email, password, box_id


def _check_cloud_url(url):
    if not isinstance(url, str):
        raise ValueError("Cloud URL is missing")

    try:
        parsed = urlsplit(url)
        port = parsed.port or 443
    except ValueError:
        raise ValueError("Cloud URL is malformed") from None

    if parsed.fragment:
        raise ValueError("Cloud URL must not contain a fragment")

    if (
        parsed.scheme != EXPECTED_ORIGIN[0]
        or parsed.hostname != EXPECTED_ORIGIN[1]
        or port != EXPECTED_ORIGIN[2]
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Cloud URL is outside the trusted Solufy origin")

    return url


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _safe_open(request):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(request, timeout=30)


def _request_json(url, method="GET", payload=None, token=None):
    _check_cloud_url(url)

    headers = {
        "Accept": "application/json",
        "User-Agent": "StoryBox/1.0",
    }
    body = None

    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")

    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method,
    )

    try:
        with _safe_open(request) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Solufy request failed with HTTP {exc.code}"
        ) from None
    except Exception as exc:
        raise RuntimeError(
            f"Solufy request failed ({type(exc).__name__})"
        ) from None

    if len(data) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Solufy response exceeded the allowed size")

    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("Solufy returned invalid JSON") from None

    if not isinstance(result, dict):
        raise RuntimeError("Solufy returned an invalid response")

    return result


def _download_tree(url, token):
    _check_cloud_url(url)

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "StoryBox/1.0",
        },
    )

    try:
        with _safe_open(request) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Story tree request failed with HTTP {exc.code}"
        ) from None
    except Exception as exc:
        raise RuntimeError(
            f"Story tree request failed ({type(exc).__name__})"
        ) from None

    if len(data) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Story tree exceeded the allowed size")

    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("Story tree is invalid JSON") from None


def _local_file_matches(path, expected_size, expected_sha):
    try:
        if not path.is_file() or path.is_symlink():
            return False

        if expected_size is not None and path.stat().st_size != expected_size:
            return False

        if expected_sha:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(128 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest().lower() != expected_sha.lower():
                return False

        return True
    except OSError:
        return False


def _story_is_unchanged(story, old_story, library_dir, tree):
    if not isinstance(old_story, dict):
        return False

    if str(old_story.get("id")) != str(story.get("id")):
        return False

    if old_story.get("version") != story.get("version"):
        return False

    old_files = old_story.get("files")
    new_files = story.get("files")

    if not isinstance(old_files, list) or not isinstance(new_files, list):
        return False

    def metadata(items):
        result = {}
        for item in items:
            if not isinstance(item, dict):
                return None
            path = item.get("path") or item.get("filename")
            if not isinstance(path, str):
                return None
            result[path] = (
                item.get("size_bytes"),
                item.get("sha256"),
            )
        return result

    old_metadata = metadata(old_files)
    new_metadata = metadata(new_files)

    if old_metadata is None or old_metadata != new_metadata:
        return False

    story_dir = library_dir / str(story["id"])
    tree_path = story_dir / "tree.json"
    if tree_path.is_symlink() or not tree_path.is_file():
        return False

    try:
        local_tree = json.loads(tree_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False

    if local_tree != tree:
        return False

    for item in new_files:
        relative = item.get("path") or item.get("filename")
        local_path = story_dir / relative
        if not _local_file_matches(
            local_path,
            item.get("size_bytes"),
            item.get("sha256"),
        ):
            return False

    return True


def _build_payload(manifest, token, local_api):
    if not isinstance(manifest, dict):
        raise ValueError("Cloud manifest is invalid")

    sync_version = manifest.get("sync_version")
    cloud_stories = manifest.get("stories")
    deleted_ids = manifest.get("deleted_story_ids", [])

    if (
        isinstance(sync_version, bool)
        or not isinstance(sync_version, int)
        or sync_version < 0
    ):
        raise ValueError("Cloud sync version is invalid")

    if not isinstance(cloud_stories, list) or not isinstance(deleted_ids, list):
        raise ValueError("Cloud manifest story data is invalid")

    # Validate the complete manifest before downloading any cloud content.
    preflight_stories = []
    for cloud_story in cloud_stories:
        if not isinstance(cloud_story, dict):
            raise ValueError("Cloud manifest contains an invalid story")

        story_id = cloud_story.get("id")
        if (
            isinstance(story_id, bool)
            or not isinstance(story_id, (int, str))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(story_id))
        ):
            raise ValueError("Cloud manifest contains an invalid story ID")

        files = cloud_story.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"Story {story_id} has no files")

        preflight_files = []
        for file_info in files:
            if not isinstance(file_info, dict):
                raise ValueError(f"Story {story_id} has invalid file metadata")

            url = _check_cloud_url(file_info.get("download_url"))
            path = file_info.get("path") or file_info.get("filename")
            local_api.safe_relative_path(path)

            preflight_files.append({
                **file_info,
                "path": path,
                "download_url": url,
            })

        _check_cloud_url(cloud_story.get("tree_url"))

        preflight_story = {
            key: cloud_story[key]
            for key in (
                "id", "title", "version", "filename",
                "format", "language", "status",
            )
            if key in cloud_story
        }
        preflight_story["files"] = preflight_files
        preflight_stories.append(preflight_story)

    local_api.validate_sync_payload({
        "sync_version": sync_version,
        "stories": preflight_stories,
        "deleted_story_ids": deleted_ids,
    })

    local_state = local_api.read_json(local_api.SYNC_FILE, {})
    if not isinstance(local_state, dict):
        local_state = {}

    old_stories = {
        str(item.get("id")): item
        for item in local_state.get("stories", [])
        if isinstance(item, dict) and item.get("id") is not None
    }

    payload_stories = []
    changed_ids = []

    for cloud_story in cloud_stories:
        if not isinstance(cloud_story, dict):
            raise ValueError("Cloud manifest contains an invalid story")

        story_id = cloud_story.get("id")
        if (
            isinstance(story_id, bool)
            or not isinstance(story_id, (int, str))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(story_id))
        ):
            raise ValueError("Cloud manifest contains an invalid story ID")

        files = cloud_story.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"Story {story_id} has no files")

        normalized_files = []
        for file_info in files:
            if not isinstance(file_info, dict):
                raise ValueError(f"Story {story_id} has invalid file metadata")

            url = _check_cloud_url(file_info.get("download_url"))
            path = file_info.get("path") or file_info.get("filename")
            if not isinstance(path, str):
                raise ValueError(f"Story {story_id} has an invalid file path")
            local_api.safe_relative_path(path)

            normalized_files.append({
                **file_info,
                "path": path,
                "download_url": url,
            })

        story = {
            key: cloud_story[key]
            for key in (
                "id", "title", "version", "filename",
                "format", "language", "status",
            )
            if key in cloud_story
        }
        story["files"] = normalized_files

        tree_url = _check_cloud_url(cloud_story.get("tree_url"))
        tree = _download_tree(tree_url, token)
        local_api.validate_story_tree(tree, str(story_id))
        story["tree"] = tree

        old_story = old_stories.get(str(story_id))
        if _story_is_unchanged(
            story,
            old_story,
            local_api.LIBRARY_DIR,
            tree,
        ):
            continue

        payload_stories.append(story)
        changed_ids.append(story_id)

    normalized_deleted = []
    for story_id in deleted_ids:
        if isinstance(story_id, bool) or not isinstance(story_id, (int, str)):
            raise ValueError("Cloud manifest contains an invalid deleted story ID")
        normalized_deleted.append(story_id)

    return {
        "sync_version": sync_version,
        "stories": payload_stories,
        "deleted_story_ids": normalized_deleted,
    }, changed_ids


def _acknowledge(box_id, token, manifest_story_ids):
    # Match the verified Postman device sync-status request.
    statuses = [
        {"id": story_id, "status": "installed"}
        for story_id in manifest_story_ids
    ]

    if not statuses:
        return

    _request_json(
        f"{API_BASE}/boxes/{box_id}/device/sync/status",
        method="POST",
        payload={
            "sync_status": "syncing",
            "stories": statuses,
        },
        token=token,
    )


def _run_cloud_sync():
    import storybox.local_api as local_api

    try:
        _set_status("syncing", "Connecting to Solufy")

        email, password, box_id = _load_credentials()

        login = _request_json(
            f"{API_BASE}/auth/login",
            method="POST",
            payload={"email": email, "password": password},
        )
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Solufy login did not return an access token")

        _set_status("syncing", "Fetching cloud manifest")

        manifest = _request_json(
            f"{API_BASE}/boxes/{box_id}/device/sync",
            token=token,
        )

        payload, changed_ids = _build_payload(
            manifest,
            token,
            local_api,
        )
        manifest_story_ids = [
            story["id"]
            for story in manifest["stories"]
        ]
        deleted_ids = payload["deleted_story_ids"]

        _set_status(
            "syncing",
            "Installing cloud changes",
            changed_stories=len(changed_ids),
            deleted_stories=len(deleted_ids),
        )

        local_api.start_sync(payload)
        with local_api.STATE_LOCK:
            worker = local_api.SYNC_THREAD
            started_progress = dict(local_api.SYNC_PROGRESS)
        if worker is None:
            raise RuntimeError("Local sync worker did not start")
        transaction_id = started_progress.get("transaction_id")

        while worker.is_alive():
            worker.join(timeout=0.25)

        with local_api.STATE_LOCK:
            progress = dict(local_api.SYNC_PROGRESS)
        committed_state = local_api.read_json(local_api.SYNC_FILE, {})

        committed = (
            progress.get("sync_status") == "completed"
            and isinstance(committed_state, dict)
            and committed_state.get("transaction_id") == transaction_id
        )

        if not committed:
            raise RuntimeError("Local story installation did not commit")

        _set_status("syncing", "Reporting completed sync to Solufy")

        _acknowledge(
            box_id,
            token,
            manifest_story_ids,
        )

        _set_status(
            "completed",
            "Cloud sync completed",
            sync_version=payload["sync_version"],
            installed=changed_ids,
            deleted=deleted_ids,
        )

    except Exception as exc:
        _set_status(
            "failed",
            str(exc) if isinstance(exc, (ValueError, RuntimeError)) else
            f"Cloud sync failed ({type(exc).__name__})",
        )


def start_cloud_sync():
    global CLOUD_SYNC_THREAD

    with CLOUD_SYNC_LOCK:
        if CLOUD_SYNC_THREAD and CLOUD_SYNC_THREAD.is_alive():
            raise RuntimeError("A cloud sync is already running")

        CLOUD_SYNC_STATUS.clear()
        CLOUD_SYNC_STATUS.update({
            "sync_status": "syncing",
            "message": "Cloud sync requested",
        })

        CLOUD_SYNC_THREAD = threading.Thread(
            target=_run_cloud_sync,
            name="storybox-cloud-sync",
            daemon=True,
        )
        CLOUD_SYNC_THREAD.start()

    return {"accepted": True}
