"""Patches: single imports from the admin panel.

Each patch is a file DATA_PATH/patches/<time>_<name>.nt with the data as it was imported,
plus a .meta.json that says who imported what. The latter lets every refresh fetch the
same thing again; ../dataset.py explains which copy ends up in the index.
"""
import json
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path

import dataset
from dblp import fetch
from dblp.signatures import has_blank_nodes, name_signatures


class PatchStore:
    def __init__(self, data_path: Path):
        self.data_path = data_path
        self.folder = data_path / "patches"
        # Held while patches are changed and while the input of an index is put together.
        self.lock = threading.Lock()

    def add(self, name: str, lines: list[str], meta: dict) -> dict:
        now = datetime.now(timezone.utc)
        safe_name = re.sub(r"[^\w-]", "_", name)
        file = self.folder / f"{now:%Y-%m-%dT%H-%M-%SZ}_{safe_name}.nt"
        with self.lock:
            self.folder.mkdir(parents=True, exist_ok=True)
            self._meta_file(file).write_text(json.dumps(
                {"timestamp": now.isoformat(), **meta, "triples": len(lines)}, indent=2), encoding="utf-8")
            file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"filename": file.name, "triples": len(lines)}

    def list(self, in_index: list[str]) -> list[dict]:
        """All patches, oldest first. `in_index`: the imports in the index being served."""
        _, states = dataset.read_fetch(self.data_path / "chunks")

        def state(name: str) -> str:
            if states.get(name, dataset.ACTIVE) != dataset.ACTIVE:
                return states[name]
            return "visible" if name in in_index else "pending"

        return [{**dataset.read_meta(p), "filename": p.name, "state": state(p.name)}
                for p in dataset.patches(self.data_path)]

    def remove(self, filename: str) -> None:
        with self.lock:
            file = next((p for p in dataset.patches(self.data_path) if p.name == filename), None)
            if file is None:
                raise FileNotFoundError(filename)
            file.unlink()
            self._meta_file(file).unlink(missing_ok=True)

    def other_workshop_title(self, abbreviation: str, title: str) -> str | None:
        """The title of an existing custom workshop that would get mixed up with this one,
        because the IRI is made from the abbreviation alone."""
        iri = fetch.custom_workshop_iri(abbreviation)
        full_title = fetch.custom_workshop_title(abbreviation, title)
        for patch in dataset.patches(self.data_path):
            other = dataset.read_meta(patch).get("details") or {}
            if "proc_iris" in other and fetch.custom_workshop_iri(other["abbreviation"]) == iri:
                if (theirs := fetch.custom_workshop_title(other["abbreviation"], other["title"])) != full_title:
                    return theirs
        return None

    def name_old_signatures(self) -> int:
        """Patches from before signatures had names (see dblp/signatures.py) would list
        authors twice. Convert them; the originals go to patches/.originals. Returns how many."""
        converted = 0
        for file in dataset.patches(self.data_path):
            lines = file.read_text(encoding="utf-8").splitlines()
            if not has_blank_nodes(lines):
                continue
            originals = self.folder / ".originals"  # files in subfolders aren't indexed
            originals.mkdir(exist_ok=True)
            shutil.copy2(file, originals / file.name)
            named = name_signatures({"patch": lines}, strict=False)["patch"]
            tmp = file.with_suffix(".tmp")
            tmp.write_text("\n".join(named) + "\n", encoding="utf-8")
            shutil.copystat(file, tmp)  # the time matters if there is no .meta.json
            tmp.replace(file)
            converted += 1
        return converted

    @staticmethod
    def _meta_file(file: Path) -> Path:
        return file.with_name(f"{file.stem}.meta.json")
