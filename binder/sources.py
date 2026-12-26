"""Where the binder's files come from. Everything after this sees only `Document`s."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from binder.documents import Document, read_document, read_folder
from gateway.client import Gateway


class DocumentSource(Protocol):
    def documents(self) -> list[Document]: ...


class LocalFolder:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def documents(self) -> list[Document]:
        return read_folder(self.folder)


class BoxFolder:
    """One Box folder, read through the connector. This class only ever sends GET."""

    PAGE = 100

    def __init__(self, gateway: Gateway, folder_id: str) -> None:
        self.gateway, self.folder_id = gateway, folder_id

    def documents(self) -> list[Document]:
        files, offset = [], 0
        while True:
            page = self.gateway.request(
                "GET", "box", f"/2.0/folders/{self.folder_id}/items",
                params={"fields": "id,name,type", "limit": self.PAGE, "offset": offset},
            ).json()
            files += [e for e in page["entries"] if e["type"] == "file"]
            offset += self.PAGE
            if offset >= page["total_count"]:
                break
        return [
            read_document(f["name"], self.gateway.request("GET", "box", f"/2.0/files/{f['id']}/content").content)
            for f in sorted(files, key=lambda f: f["name"])
        ]
