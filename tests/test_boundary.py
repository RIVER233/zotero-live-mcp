import ast
from pathlib import Path


def test_no_kb_or_warpbeam_dependencies():
    """Keep zotero-live-mcp strictly standalone: zero KB or WarpBeam code imports."""
    forbidden = {
        "pipeline",
        "core",
        "clients",
        "figurekit",
        "modules",
        "zotero",
        "config",
        "warpbeam",
    }
    for path in (Path(__file__).parents[1] / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for name in node.names:
                    assert name.name.split(".")[0] not in forbidden, path
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                assert node.module.split(".")[0] not in forbidden, path
