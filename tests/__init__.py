import os
import tempfile

os.environ.setdefault("ORC_TURN_LOG", "0")  # ходы фейковых движков — не в var/model_turns.jsonl
# данные opencode демона (opencode_server.data_home) — не настоящий ~/.local/share/orc: тест, дошедший до окружения
# движка с настоящим ~/.config/orc, переносил туда базу сессий (26.11 — устаревшая копия ушла в живой демон)
os.environ.setdefault("ORC_OPENCODE_DATA", tempfile.mkdtemp(prefix="orc_test_opencode_data_"))
