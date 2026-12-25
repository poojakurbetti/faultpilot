"""Self-contained HTML reports."""

import json
from pathlib import Path

WEB = Path(__file__).with_name("web")

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Chaos report</title><style>%s</style></head>
<body><main><h1>Chaos report</h1><p class="muted" id="sub"></p><div id="all"></div></main>
<script>%s
const runs = %s;
document.getElementById('sub').textContent = [...new Set(runs.map((r) => `${r.system}, ${r.environment}`))].join('; ') + ` · ${runs[0].started.slice(0, 10)}`;
for (const r of runs) { const s = document.createElement('section'); s.className = 'panel'; document.getElementById('all').append(s); FP.result(s, r); }
</script></body></html>"""


def render(results):
    data = json.dumps(results).replace("<", "\\u003c")
    return PAGE % ((WEB / "style.css").read_text(), (WEB / "chart.js").read_text(), data)
