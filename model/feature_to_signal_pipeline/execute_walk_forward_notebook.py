#!/usr/bin/env python3
from __future__ import annotations

import json
from pathlib import Path


def main() -> int:
    project_root = Path(__file__).resolve().parent
    notebook_path = project_root / "walk_forward_t_plus_1.ipynb"
    with notebook_path.open("r", encoding="utf-8") as handle:
        notebook = json.load(handle)

    namespace = {"__name__": "__main__"}
    for cell in notebook["cells"]:
        if cell.get("cell_type") != "code":
            continue
        cell_id = cell.get("id", "unknown")
        print("[notebook cell] %s" % cell_id, flush=True)
        source = "".join(cell.get("source", []))
        exec(compile(source, "%s#%s" % (notebook_path, cell_id), "exec"), namespace)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
