"""Test-only save barrier around the existing fake long engine, using the real worker CLI/control reader."""
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]


def main():
    if not os.environ.get('PYTEST_CURRENT_TEST'):
        raise RuntimeError('test worker requires pytest isolation')
    from cozone.core import worker
    from cozone.__main__ import main as application_main

    gate = Path(os.environ['OG_V020_CONTROL_GATE'])
    factory = worker.fake_long_engine

    def controlled_engine(spec):
        engine = factory(spec)
        if engine is None:
            raise RuntimeError('test worker only accepts configured fake long tasks')
        save = engine._save

        def save_after_permission(task_spec, **fields):
            if 'done' in fields:
                gate.with_suffix('.entered.json').write_text(json.dumps(
                    {'pid': os.getpid(), 'task_id': task_spec.id, 'fields': fields}), 'utf-8')
                deadline = time.monotonic() + 20
                while not gate.exists():
                    if time.monotonic() > deadline:
                        raise TimeoutError('parent did not release test save barrier')
                    time.sleep(.01)
                if os.environ.get('OG_V020_CONTROL_FAIL_SAVE') == '1':
                    raise OSError('synthetic resume-state save failure')
            return save(task_spec, **fields)

        engine._save = save_after_permission
        return engine

    worker.fake_long_engine = controlled_engine
    sys.argv = [str(ROOT / 'cozone/__main__.py'), '--worker']
    return application_main()


if __name__ == '__main__':
    raise SystemExit(main())
