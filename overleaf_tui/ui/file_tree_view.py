"""Project file tree widget: folders, documents and binary files of one project, with file-operation keys.

Input : a FileTree (overleaf_tui.file_tree), rebuilt after every TreeEvent.
Output: Textual Tree nodes whose data is (entity_type, entity_id); the file-operation keys run actions
        on the editor screen (``screen.new_doc`` ...), so they only apply while the tree has focus.
"""

from __future__ import annotations

import posixpath

from rich.text import Text
from textual.binding import Binding
from textual.widgets import Tree

from overleaf_tui.file_tree import FileTree

# Entity types sort folders first, then documents, then binary files (like the web file tree).
ENTITY_TYPE_ORDER = {"folder": 0, "doc": 1, "file": 2}


class ProjectTree(Tree[tuple[str, str]]):
    """File tree of the open project; node data is (entity_type, entity_id)."""

    BINDINGS = [
        Binding("n", "screen.new_doc", "New file"),
        Binding("N", "screen.new_folder", "New folder"),
        Binding("u", "screen.upload", "Upload"),
        Binding("r", "screen.rename", "Rename"),
        Binding("m", "screen.move", "Move"),
        Binding("delete", "screen.delete_entity", "Delete"),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(Text("Project"), **kwargs)
        self.show_root = True
        self.collapsed_folder_ids: set[str] = set()

    def rebuild(self, tree: FileTree, project_name: str, root_doc_id: str | None) -> None:
        """Replace all nodes with the current tree, keeping collapsed folders and the cursor."""
        cursor_entity_id = None
        if self.cursor_node is not None and self.cursor_node.data is not None:
            cursor_entity_id = self.cursor_node.data[1]

        # Group the flat walk by parent folder path, then add children in display order.
        children_by_parent: dict[str, list[tuple[str, str, dict]]] = {}
        for path, entity_type, entity in tree.walk():
            parent_path = posixpath.dirname(path)
            children_by_parent.setdefault(parent_path, []).append((path, entity_type, entity))

        self.clear()
        self.root.set_label(Text(project_name, style="bold"))
        self.root.data = ("folder", tree.root_folder["_id"])
        nodes_by_entity_id = {tree.root_folder["_id"]: self.root}
        self._add_children(self.root, "", children_by_parent, root_doc_id, nodes_by_entity_id)
        self.root.expand()

        if cursor_entity_id in nodes_by_entity_id:
            # New nodes get their line numbers when the tree is next rendered, so move the cursor after that.
            self.call_after_refresh(self.move_cursor, nodes_by_entity_id[cursor_entity_id])

    def _add_children(self, parent_node, parent_path: str, children_by_parent: dict, root_doc_id, nodes_by_entity_id: dict) -> None:
        """Add the entities of one folder under parent_node, recursing into sub-folders."""
        children = children_by_parent.get(parent_path, [])
        children.sort(key=lambda child: (ENTITY_TYPE_ORDER[child[1]], child[2]["name"].lower()))
        for path, entity_type, entity in children:
            entity_id = entity["_id"]
            if entity_type == "folder":
                node = parent_node.add(
                    Text(entity["name"] + "/", style="bold"),
                    data=("folder", entity_id),
                    expand=entity_id not in self.collapsed_folder_ids,
                )
                self._add_children(node, path, children_by_parent, root_doc_id, nodes_by_entity_id)
            else:
                node = parent_node.add_leaf(entity_label(entity, entity_type, entity_id == root_doc_id), data=(entity_type, entity_id))
            nodes_by_entity_id[entity_id] = node

    def on_tree_node_collapsed(self, event: Tree.NodeCollapsed) -> None:
        """Remember collapsed folders so a rebuild after a remote change keeps them collapsed."""
        if event.node.data is not None:
            self.collapsed_folder_ids.add(event.node.data[1])

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        if event.node.data is not None:
            self.collapsed_folder_ids.discard(event.node.data[1])


def entity_label(entity: dict, entity_type: str, is_root_doc: bool) -> Text:
    """Label of a document or binary file; the root document is marked like the web's main-file badge."""
    if entity_type == "file":
        return Text.assemble((entity["name"], "italic"), ("  binary", "dim"))
    if is_root_doc:
        return Text.assemble(entity["name"], ("  \u2605 main", "bold yellow"))
    return Text(entity["name"])
