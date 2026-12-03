#!/usr/bin/env python
"""Write docs/judge-pack-compatibility.md from the judge configs and the scenario packs.

    python scripts/generate_compatibility_doc.py           # rewrite the page
    python scripts/generate_compatibility_doc.py --check   # exit 1 if it is out of date

Run it after adding a pack or a judge, or after changing a judge's ``requires`` or
``PACK_REQUIREMENTS``. ``tests/test_compatibility.py`` fails while the page is out of date.
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from simpleaudit.compatibility import DOC_PATH, render_markdown  # noqa: E402


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    path = REPO / DOC_PATH
    text = render_markdown()
    if "--check" in args:
        if path.exists() and path.read_text(encoding="utf-8") == text:
            print(f"{DOC_PATH} is up to date.")
            return 0
        print(f"{DOC_PATH} is out of date. Run: python scripts/generate_compatibility_doc.py")
        return 1
    path.write_text(text, encoding="utf-8")
    print(f"Wrote {DOC_PATH}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
