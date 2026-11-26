"""Перенесён в services/integrations/netbird.py. Заглушка старого пути: запуск (opencode.json, systemd, -m) и старые импорты."""
import os
import sys

if __name__ == "__main__":  # запуск по старому пути / -m
    sys.path.insert(0, os.path.expanduser("~/atom"))
    import runpy

    runpy.run_module("orchestrator.services.integrations.netbird", run_name="__main__", alter_sys=True)
else:
    from orchestrator.services.integrations import netbird as _m

    sys.modules[__name__] = _m
