import atexit
import os
import shutil
import tempfile

os.environ.setdefault("ORC_TURN_LOG", "0")  # ходы фейковых движков — не в var/model_turns.jsonl

# 27.11 (ревью): каждый прогон оставлял в /tmp ~620 каталогов mkdtemp и копию живой базы opencode (343 МБ; к 27.11 —
# 253 копии, 32 ГБ). Все временные каталоги прогона — внутри одного, он удаляется при выходе.
_RUN_TMP = tempfile.mkdtemp(prefix="orc_tests_")
tempfile.tempdir = _RUN_TMP
atexit.register(shutil.rmtree, _RUN_TMP, True)

# данные opencode демона (opencode_server.data_home) — не настоящий ~/.local/share/orc: тест, дошедший до окружения
# движка с настоящим ~/.config/orc, переносил туда базу сессий (26.11 — устаревшая копия ушла в живой демон).
# Пустая opencode.db — признак «уже перенесено»: data_home не копирует живую базу в тестовый каталог.
_OC_DATA = os.environ.setdefault("ORC_OPENCODE_DATA", os.path.join(_RUN_TMP, "opencode_data"))
os.makedirs(os.path.join(_OC_DATA, "opencode"), exist_ok=True)
open(os.path.join(_OC_DATA, "opencode", "opencode.db"), "a").close()

# файлы слотов модели (core/slots) — не var/locks живого демона: тесты из основного чекаута иначе делили бы с ним слоты
from orchestrator.core import slots as _slots  # noqa: E402

_slots.LOCKDIR = os.path.join(_RUN_TMP, "slot_locks")
