"""Refresh scale/data/overture_index.json for the newest Overture release."""

import json
from pathlib import Path
import tempfile

from scale.overture import PACKAGED_INDEX, THEMES, OvertureSource

source = OvertureSource(Path(tempfile.mkdtemp()))
release = source.releases()[-1]
files = {}
for kind in THEMES:
    files[kind] = [[key.rsplit("/", 1)[-1], *rest] for key, *rest in source.build_index(kind, release)]
    print(kind, len(files[kind]))
lines = ",\n".join(f'  "{kind}": [\n' + ",\n".join(f"   {json.dumps(row)}" for row in rows) + "\n  ]"
                   for kind, rows in files.items())
PACKAGED_INDEX.write_text(f'{{\n "release": "{release}",\n "files": {{\n{lines}\n }}\n}}\n')
