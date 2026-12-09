"""Пути внутри репы оркестратора — одно место вместо «N раз dirname от __file__» в каждом модуле (модули
переезжают по подпакетам, а корень репы — нет)."""

import os

ROOT = os.path.dirname(os.path.abspath(__file__))  # корень репы orchestrator (config/, var/, core/services/…)
