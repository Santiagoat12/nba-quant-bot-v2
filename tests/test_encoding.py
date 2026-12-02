from pathlib import Path


def test_no_mojibake_in_python_or_markdown():
    root = Path(__file__).resolve().parents[1]
    bad = []
    for pattern in ("*.py", "*.md"):
        for path in root.rglob(pattern):
            if any(part in {".venv", "__pycache__", ".git"} for part in path.parts):
                continue
            if path.name == "test_encoding.py":
                continue
            text = path.read_text(encoding="utf-8")
            for marker in ("Ã", "ðŸ", "â€"):
                if marker in text:
                    bad.append((str(path.relative_to(root)), marker))
    assert not bad, f"mojibake detectado: {bad[:10]}"
