"""Unit tests for overleaf_tui.file_tree.FileTree (paths, lookups, walk order, server tree events).

Run: .venv/bin/python -m pytest tests/test_file_tree.py -q
"""

import pytest

from overleaf_tui.file_tree import FileTree


def sample_root_folder() -> dict:
    """A root folder shaped like joinProjectResponse.project.rootFolder[0] (ProjectEditorHandler.mjs)."""
    deep_folder = {"_id": "deep", "name": "deep", "folders": [], "fileRefs": [], "docs": [{"_id": "deep-doc", "name": "a.tex"}]}
    sections_folder = {
        "_id": "sections",
        "name": "sections",
        "folders": [deep_folder],
        "fileRefs": [],
        "docs": [{"_id": "intro", "name": "intro.tex"}],
    }
    figure = {"_id": "figure", "name": "figure.png", "linkedFileData": None, "created": "2026-12-01T10:00:00.000Z", "hash": "0" * 40}
    return {"_id": "root", "name": "rootFolder", "folders": [sections_folder], "fileRefs": [figure], "docs": [{"_id": "main", "name": "main.tex"}]}


def walked(tree: FileTree) -> list[tuple[str, str]]:
    """(path, entity type) pairs in walk order."""
    return [(path, entity_type) for path, entity_type, _entity in tree.walk()]


def test_paths_types_and_lookups():
    tree = FileTree(sample_root_folder())
    assert tree.path_of("root") == ""
    assert tree.path_of("main") == "main.tex"
    assert tree.path_of("deep-doc") == "sections/deep/a.tex"
    assert tree.entity_type_of("sections") == "folder"
    assert tree.entity_type_of("intro") == "doc"
    assert tree.entity_type_of("figure") == "file"
    assert tree.find_by_path("") is tree.root_folder
    assert tree.find_by_path("sections/intro.tex")["_id"] == "intro"
    assert tree.find_by_path("sections/deep")["_id"] == "deep"
    assert tree.find_by_path("figure.png")["_id"] == "figure"
    assert tree.find_by_path("sections/missing.tex") is None
    assert tree.find_by_path("nowhere/intro.tex") is None
    assert "intro" in tree and "ghost" not in tree


def test_walk_is_depth_first_folders_then_docs_then_files():
    tree = FileTree(sample_root_folder())
    assert walked(tree) == [
        ("sections", "folder"),
        ("sections/deep", "folder"),
        ("sections/deep/a.tex", "doc"),
        ("sections/intro.tex", "doc"),
        ("main.tex", "doc"),
        ("figure.png", "file"),
    ]


def test_new_doc_file_and_folder_events():
    tree = FileTree(sample_root_folder())
    tree.apply_event("reciveNewDoc", ["sections", {"_id": "new-doc", "name": "new.tex"}, "editor", "user-1"])
    tree.apply_event("reciveNewFile", ["root", {"_id": "logo", "name": "logo.png", "hash": "1" * 40}, "upload", None, "user-1"])
    # A new folder may arrive without child lists; docs can then be created inside it.
    tree.apply_event("reciveNewFolder", ["root", {"_id": "figures", "name": "figures"}, "user-1"])
    tree.apply_event("reciveNewDoc", ["figures", {"_id": "caption", "name": "caption.tex"}, "editor", "user-1"])

    assert tree.path_of("new-doc") == "sections/new.tex"
    assert tree.entity_type_of("logo") == "file"
    assert tree.find_by_path("figures/caption.tex")["_id"] == "caption"
    assert ("figures", "folder") in walked(tree)


def test_rename_changes_the_paths_below_a_folder():
    tree = FileTree(sample_root_folder())
    tree.apply_event("reciveEntityRename", ["sections", "chapters"])
    assert tree.path_of("deep-doc") == "chapters/deep/a.tex"
    assert tree.find_by_path("chapters/intro.tex")["_id"] == "intro"
    assert tree.find_by_path("sections/intro.tex") is None


def test_move_reparents_entities_with_their_contents():
    tree = FileTree(sample_root_folder())
    tree.apply_event("reciveEntityMove", ["deep", "root"])
    tree.apply_event("reciveEntityMove", ["main", "sections"])
    assert tree.path_of("deep-doc") == "deep/a.tex"
    assert tree.path_of("main") == "sections/main.tex"
    assert [folder["_id"] for folder in tree.find_by_path("sections")["folders"]] == []
    assert [doc["_id"] for doc in tree.root_folder["docs"]] == []


def test_removing_a_folder_drops_everything_inside_it():
    tree = FileTree(sample_root_folder())
    tree.apply_event("removeEntity", ["sections", "editor"])
    assert "sections" not in tree and "intro" not in tree and "deep-doc" not in tree
    assert walked(tree) == [("main.tex", "doc"), ("figure.png", "file")]


def test_events_about_unknown_ids_change_nothing():
    tree = FileTree(sample_root_folder())
    before = walked(tree)
    tree.apply_event("removeEntity", ["ghost", "editor"])
    tree.apply_event("reciveEntityRename", ["ghost", "boo.tex"])
    tree.apply_event("reciveEntityMove", ["main", "ghost-folder"])
    tree.apply_event("reciveNewDoc", ["ghost-folder", {"_id": "orphan", "name": "orphan.tex"}, "editor", "user-1"])
    assert walked(tree) == before
    assert "orphan" not in tree


def test_unknown_event_name_raises():
    tree = FileTree(sample_root_folder())
    with pytest.raises(ValueError):
        tree.apply_event("otUpdateApplied", [{"doc": "main", "v": 1}])
