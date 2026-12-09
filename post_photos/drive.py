"""Google Drive storage: the only durable store this pipeline writes to.

The store interface has no delete or trash on purpose. Replaced files are
moved (or copied) into a quarantine folder instead. ``guarded`` refuses any
write that touches a protected folder.

Two implementations share one interface:
- ``GoogleDriveStore``: Drive API v3 (an authorized-user token).
- ``LocalDriveStore``: a directory standing in for Drive, for tests and dry runs.
"""
import json
import os
import shutil
import uuid

from . import jsonio

# Folders that must never be written to, moved from, or reorganized by this
# pipeline. IDs come from the environment (colon separated).
PROTECTED_FOLDER_IDS = tuple(x for x in os.environ.get("PROTECTED_FOLDER_IDS", "").split(":") if x)
PROTECTED_FOLDER_NAMES = ("quarantine-dedupe-20261130",)

SCOPES = ["https://www.googleapis.com/auth/drive"]


class ProtectedFolderError(PermissionError):
    pass


class LocalDriveStore:
    """Directory-backed fake Drive. Folder IDs are arbitrary strings."""

    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, "blobs"), exist_ok=True)
        self._idx_path = os.path.join(root, "index.json")

    def _idx(self):
        return jsonio.read_json(self._idx_path, {})

    def _save(self, idx):
        jsonio.write_json_atomic(self._idx_path, idx)

    def _blob(self, fid):
        return os.path.join(self.root, "blobs", fid)

    def _meta(self, fid, m):
        return {"id": fid, "name": m["name"], "size": m["size"], "md5": m["md5"], "parents": list(m["parents"])}

    def list_folder(self, folder_id):
        return [self._meta(fid, m) for fid, m in sorted(self._idx().items()) if folder_id in m["parents"]]

    def get(self, file_id):
        m = self._idx().get(file_id)
        if m is None:
            raise FileNotFoundError(file_id)
        return self._meta(file_id, m)

    def upload(self, local_path, folder_id, name):
        fid = uuid.uuid4().hex[:16]
        shutil.copyfile(local_path, self._blob(fid))
        idx = self._idx()
        idx[fid] = {"name": name, "parents": [folder_id], "size": os.path.getsize(local_path),
                    "md5": jsonio.md5_file(local_path)}
        self._save(idx)
        return fid

    def update(self, file_id, local_path):
        idx = self._idx()
        shutil.copyfile(local_path, self._blob(file_id))
        idx[file_id].update(size=os.path.getsize(local_path), md5=jsonio.md5_file(local_path))
        self._save(idx)

    def download(self, file_id, dest):
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        shutil.copyfile(self._blob(file_id), dest)

    def copy(self, file_id, folder_id, name):
        return self.upload(self._blob(file_id), folder_id, name)

    def move(self, file_id, to_folder_id):
        idx = self._idx()
        idx[file_id]["parents"] = [to_folder_id]
        self._save(idx)

    def _corrupt(self, file_id):  # test hook: simulate a damaged upload
        with open(self._blob(file_id), "r+b") as f:
            f.seek(0)
            f.write(b"XXXX")


class GoogleDriveStore:
    """Drive API v3. Construct with ``from_env`` or inject a service (tests)."""

    def __init__(self, service, media_upload, downloader):
        self.service = service
        self.media_upload = media_upload
        self.downloader = downloader

    @classmethod
    def from_env(cls, credentials_path=""):
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
        if credentials_path:
            from google.oauth2.credentials import Credentials
            creds = Credentials.from_authorized_user_file(credentials_path, SCOPES)
        else:  # ADC
            import google.auth
            creds, _ = google.auth.default(scopes=SCOPES)
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        return cls(svc, lambda path, **kw: MediaFileUpload(path, resumable=True, chunksize=8 << 20, **kw),
                   MediaIoBaseDownload)

    FIELDS = "id, name, size, md5Checksum, parents"

    @staticmethod
    def _norm(f):
        return {"id": f["id"], "name": f.get("name"), "size": int(f["size"]) if f.get("size") else None,
                "md5": f.get("md5Checksum"), "parents": f.get("parents", [])}

    def list_folder(self, folder_id):
        out, token = [], None
        while True:
            resp = self.service.files().list(
                q=f"'{folder_id}' in parents and trashed = false", pageSize=1000, pageToken=token,
                fields=f"nextPageToken, files({self.FIELDS})", supportsAllDrives=True,
                includeItemsFromAllDrives=True).execute()
            out += [self._norm(f) for f in resp.get("files", [])]
            token = resp.get("nextPageToken")
            if not token:
                return out

    def get(self, file_id):
        return self._norm(self.service.files().get(fileId=file_id, fields=self.FIELDS,
                                                   supportsAllDrives=True).execute())

    def upload(self, local_path, folder_id, name):
        media = self.media_upload(local_path)
        f = self.service.files().create(body={"name": name, "parents": [folder_id]}, media_body=media,
                                        fields="id", supportsAllDrives=True).execute()
        return f["id"]

    def update(self, file_id, local_path):
        media = self.media_upload(local_path)
        self.service.files().update(fileId=file_id, media_body=media, fields="id",
                                    supportsAllDrives=True).execute()

    def download(self, file_id, dest):
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        req = self.service.files().get_media(fileId=file_id, supportsAllDrives=True)
        tmp = dest + ".part"
        with open(tmp, "wb") as fh:
            dl = self.downloader(fh, req, chunksize=32 << 20)
            done = False
            while not done:
                _, done = dl.next_chunk()
        os.replace(tmp, dest)

    def copy(self, file_id, folder_id, name):
        f = self.service.files().copy(fileId=file_id, body={"name": name, "parents": [folder_id]},
                                      fields="id", supportsAllDrives=True).execute()
        return f["id"]

    def move(self, file_id, to_folder_id):
        parents = ",".join(self.get(file_id)["parents"])
        self.service.files().update(fileId=file_id, addParents=to_folder_id, removeParents=parents,
                                    fields="id, parents", supportsAllDrives=True).execute()


class _Guarded:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    @staticmethod
    def _check_folder(folder_id):
        if folder_id in PROTECTED_FOLDER_IDS:
            raise ProtectedFolderError(f"refusing to write into protected folder {folder_id}")

    def _check_file(self, file_id):
        for p in self.inner.get(file_id)["parents"]:
            self._check_folder(p)

    def upload(self, local_path, folder_id, name):
        self._check_folder(folder_id)
        return self.inner.upload(local_path, folder_id, name)

    def copy(self, file_id, folder_id, name):
        self._check_folder(folder_id)
        return self.inner.copy(file_id, folder_id, name)

    def update(self, file_id, local_path):
        self._check_file(file_id)
        return self.inner.update(file_id, local_path)

    def move(self, file_id, to_folder_id):
        self._check_file(file_id)
        self._check_folder(to_folder_id)
        return self.inner.move(file_id, to_folder_id)


def guarded(store):
    return store if isinstance(store, _Guarded) else _Guarded(store)


def download_json(store, file_id, work_path, default=None):
    if not file_id:
        return default
    store.download(file_id, work_path)
    with open(work_path, encoding="utf-8") as f:
        return json.load(f)

