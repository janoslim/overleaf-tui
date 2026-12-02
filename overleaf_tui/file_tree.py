"""Project file tree kept in sync with Overleaf's real-time file tree events.

Input : the `project.rootFolder[0]` dict from `joinProjectResponse`
        (folders `{_id, name, folders, fileRefs, docs}`, docs `{_id, name}`, files `{_id, name, ...}`;
        services/web/app/src/Features/Project/ProjectEditorHandler.mjs L96-L124), then the server's
        tree events (spelling as sent by services/web/app/src/Features/Editor/EditorController.mjs).
Output: path lookups (`path_of`, `find_by_path`, `entity_type_of`) and a depth-first `walk()`.
Run   : imported by overleaf_tui.realtime; tests in tests/test_file_tree.py.

Paths are "/"-joined entity names below the root folder ("main.tex", "sections/intro.tex");
the root folder itself has the empty path "".
"""

from dataclasses import dataclass
from typing import Iterator

# The list inside a folder dict that holds each entity type (names as sent by the server).
CHILD_LIST_KEY_BY_TYPE = {"folder": "folders", "doc": "docs", "file": "fileRefs"}
# Real-time events that change the tree (spelling as sent by the server).
TREE_EVENTS = {"reciveNewDoc", "reciveNewFile", "reciveNewFolder", "removeEntity", "reciveEntityRename", "reciveEntityMove"}


@dataclass
class _Node:
    """Index entry for one entity: what it is, its dict (shared with the tree), and its parent folder id."""

    entity_type: str  # "folder" | "doc" | "file"
    entity: dict
    parent_id: str | None  # None only for the root folder


class FileTree:
    """Mutable project tree with an id index, updated in place by `apply_event`."""

    def __init__(self, root_folder: dict) -> None:
        """Index `root_folder` (the joinProjectResponse dict, kept and mutated in place)."""
        self.root_folder = root_folder
        self._nodes: dict[str, _Node] = {}
        self._index_folder(root_folder, parent_id=None)

    # ── Queries ───────────────────────────────────────────────────────────

    def __contains__(self, entity_id: str) -> bool:
        """True while `entity_id` (folder, doc or file) is in the tree."""
        return entity_id in self._nodes

    def path_of(self, entity_id: str) -> str:
        """Return the entity's path below the root ("" for the root folder); KeyError if unknown."""
        names = []
        node = self._nodes[entity_id]
        while node.parent_id is not None:
            names.append(node.entity["name"])
            node = self._nodes[node.parent_id]
        return "/".join(reversed(names))

    def find_by_path(self, path: str) -> dict | None:
        """Return the folder/doc/file dict at `path`, or None when nothing has that path."""
        folder = self.root_folder
        if path == "":
            return folder
        names = path.split("/")
        # Descend through the parent folders; names are unique within one folder on Overleaf.
        for name in names[:-1]:
            folder = _child_named(folder["folders"], name)
            if folder is None:
                return None
        for list_key in CHILD_LIST_KEY_BY_TYPE.values():
            entity = _child_named(folder[list_key], names[-1])
            if entity is not None:
                return entity
        return None

    def entity_type_of(self, entity_id: str) -> str:
        """Return "folder", "doc" or "file" (the entity_type the HTTP rename/move/delete routes expect)."""
        return self._nodes[entity_id].entity_type

    def walk(self) -> Iterator[tuple[str, str, dict]]:
        """Yield `(path, entity_type, entity)` depth-first: each folder before its contents, root excluded."""
        yield from self._walk_folder(self.root_folder, "")

    # ── Server events ─────────────────────────────────────────────────────

    def apply_event(self, name: str, args: list) -> None:
        """Apply one real-time tree event; argument order per EditorController.mjs.

        reciveNewDoc(folderId, doc, source, userId)                  L56-L63
        reciveNewFile(folderId, fileRef, source, linkedFileData, userId)  L98-L106
        reciveNewFolder(folderId, folder, userId)                    L712-L718
        removeEntity(entityId, source)                               L388-L393
        reciveEntityRename(entityId, newName)                        L484-L489
        reciveEntityMove(entityId, folderId)                         L522-L527

        An event about an id we never saw changes nothing, like the web's mutateInTree
        (file-tree/util/mutate-in-tree.js L48-L73): an entity created just before we joined is
        missing from our snapshot and must not break the connection.
        """
        if name not in TREE_EVENTS:
            raise ValueError(f"not a file tree event: {name}")
        referenced_ids = [args[0], args[1]] if name == "reciveEntityMove" else [args[0]]
        if any(entity_id not in self._nodes for entity_id in referenced_ids):
            return
        if name == "reciveNewDoc":
            self._add_entity("doc", args[1], args[0])
        elif name == "reciveNewFile":
            self._add_entity("file", args[1], args[0])
        elif name == "reciveNewFolder":
            self._add_entity("folder", args[1], args[0])
        elif name == "removeEntity":
            self._remove_entity(args[0])
        elif name == "reciveEntityRename":
            self._nodes[args[0]].entity["name"] = args[1]
        else:
            self._move_entity(args[0], args[1])

    # ── Internals ─────────────────────────────────────────────────────────

    def _index_folder(self, folder: dict, parent_id: str | None) -> None:
        """Index `folder` and everything below it; missing child lists are created empty."""
        self._nodes[folder["_id"]] = _Node("folder", folder, parent_id)
        for list_key in CHILD_LIST_KEY_BY_TYPE.values():
            folder.setdefault(list_key, [])
        for child_folder in folder["folders"]:
            self._index_folder(child_folder, folder["_id"])
        for doc in folder["docs"]:
            self._nodes[doc["_id"]] = _Node("doc", doc, folder["_id"])
        for file in folder["fileRefs"]:
            self._nodes[file["_id"]] = _Node("file", file, folder["_id"])

    def _add_entity(self, entity_type: str, entity: dict, parent_id: str) -> None:
        """Append a new entity to its parent folder and index it (a new folder may carry children)."""
        parent = self._nodes[parent_id].entity
        parent[CHILD_LIST_KEY_BY_TYPE[entity_type]].append(entity)
        if entity_type == "folder":
            self._index_folder(entity, parent_id)
        else:
            self._nodes[entity["_id"]] = _Node(entity_type, entity, parent_id)

    def _remove_entity(self, entity_id: str) -> None:
        """Detach the entity from its parent and drop it (and, for a folder, its contents) from the index."""
        node = self._nodes[entity_id]
        self._detach(node)
        if node.entity_type == "folder":
            for _path, _entity_type, child in self._walk_folder(node.entity, ""):
                del self._nodes[child["_id"]]
        del self._nodes[entity_id]

    def _move_entity(self, entity_id: str, folder_id: str) -> None:
        """Move the entity (with any contents) under `folder_id`."""
        node = self._nodes[entity_id]
        self._detach(node)
        new_parent = self._nodes[folder_id].entity
        new_parent[CHILD_LIST_KEY_BY_TYPE[node.entity_type]].append(node.entity)
        node.parent_id = folder_id

    def _detach(self, node: _Node) -> None:
        """Remove the node's dict from its parent's child list (compared by identity)."""
        siblings = self._nodes[node.parent_id].entity[CHILD_LIST_KEY_BY_TYPE[node.entity_type]]
        siblings[:] = [sibling for sibling in siblings if sibling is not node.entity]

    def _walk_folder(self, folder: dict, folder_path: str) -> Iterator[tuple[str, str, dict]]:
        """Yield the contents of `folder` depth-first, paths prefixed with `folder_path`."""
        prefix = f"{folder_path}/" if folder_path else ""
        for child_folder in folder["folders"]:
            child_path = prefix + child_folder["name"]
            yield child_path, "folder", child_folder
            yield from self._walk_folder(child_folder, child_path)
        for doc in folder["docs"]:
            yield prefix + doc["name"], "doc", doc
        for file in folder["fileRefs"]:
            yield prefix + file["name"], "file", file


def _child_named(children: list[dict], name: str) -> dict | None:
    """Return the child dict called `name`, or None."""
    for child in children:
        if child["name"] == name:
            return child
    return None
