"""Report jobs whose Muse analyst reply needed JSON self-repair.

Run: python tools/check_luna_diag.py
Read-only: inspects outputs/*/meta.json, contacts nothing.
"""
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPAIR_MARKERS = ('JSON', 'sửa đầu ra', 'sua dau ra')


def touched(meta):
    if (meta.get('analysis_error') or meta.get('luna_error')):
        return True
    return any(any(mark in str(entry.get('message')) for mark in REPAIR_MARKERS)
               for entry in (meta.get('log') or []))


def main():
    rows = []
    for path in (ROOT / 'outputs').glob('*/meta.json'):
        try:
            rows.append((path.stat().st_mtime, path, json.loads(path.read_text(encoding='utf-8'))))
        except (OSError, ValueError):
            continue
    rows.sort(reverse=True)
    hits = [item for item in rows if touched(item[2])]

    print(f'total jobs={len(rows)}  needing JSON self-repair={len(hits)}')
    for mtime, path, meta in hits[:6]:
        print('=' * 68)
        print(f'job {path.parent.name[:8]}  at {time.strftime("%H:%M:%S", time.localtime(mtime))}')
        print(f'  status={meta.get("status")} kind={meta.get("media_kind")} '
              f'workflow={bool(meta.get("workflow_id"))} analysis={meta.get("analysis")}')
        prep = meta.get('preparation')
        print(f'  preparation={"ready dict" if isinstance(prep, dict) else prep}')
        print(f'  message={str(meta.get("message"))[:200]}')
        error = (meta.get('analysis_error') or meta.get('luna_error'))
        if error:
            print(f'  analysis_error.stage={error.get("stage")} model={error.get("model")}')
            print(f'  analysis_error.message={str(error.get("message"))[:200]}')
            print(f'  analysis_error.response={str(error.get("response"))[:300]!r}')
        repairs = [e for e in (meta.get('log') or [])
                   if any(mark in str(e.get('message')) for mark in REPAIR_MARKERS)]
        print(f'  repair attempts logged={len(repairs)}')
        for entry in (meta.get('log') or [])[-12:]:
            stamp = time.strftime('%H:%M:%S', time.localtime(entry.get('at', 0)))
            print(f'    {stamp}  {str(entry.get("message"))[:150]}')


if __name__ == '__main__':
    main()
