"""Угадывание proto по данным, когда тип топика в бэге не записан (UnknownBlobData, 20.11: FusedOdometry =
EgoPoseFused). Проверка на 81 топике с известным типом: 78 верно, 3 «не знаю», ошибок нет."""

import unittest
from types import SimpleNamespace
from unittest import mock

try:
    from google.protobuf import wrappers_pb2
except ImportError:  # на хосте protobuf нет — тесты только в контейнере
    raise unittest.SkipTest("нет protobuf")

from orchestrator.core.services.bags import read as R


class _Bag:
    def __init__(self, payloads):
        self.payloads = payloads

    def topic_timestamps(self, name):
        return list(range(len(self.payloads)))

    def single_type_generator_by_ts(self, name, ts):
        for t in ts:
            yield 0, 0, self.payloads[t]


def _named(name, base):
    """Класс-обёртка с другим коротким именем (как тип, названный по топику)."""
    desc = SimpleNamespace(name=name, full_name=f"x.{name}")
    return type(name, (), {"DESCRIPTOR": desc, "FromString": staticmethod(base.FromString)})


class TestGuessType(unittest.TestCase):
    def setUp(self):
        R._GUESSED.clear()

    def guess(self, payloads, cands, topic="/a/b/Topic"):
        with mock.patch.object(R, "_candidates", return_value=cands):
            return R.guess_type(_Bag(payloads), topic, "/root", "BAG_X")

    def test_unknown_fields_rule_out_a_type(self):
        data = wrappers_pb2.StringValue(value="hello").SerializeToString()
        # Int64Value: поле 1 — varint, а в данных length-delimited → не разбирается без остатка
        self.assertIs(
            self.guess([data] * 3, [wrappers_pb2.Int64Value, wrappers_pb2.StringValue]), wrappers_pb2.StringValue
        )

    def test_tie_is_unknown(self):
        data = wrappers_pb2.DoubleValue(value=1.5).SerializeToString()
        self.assertIsNone(self.guess([data], [wrappers_pb2.DoubleValue, wrappers_pb2.DoubleValue]))

    def test_type_named_like_topic_wins(self):
        data = wrappers_pb2.DoubleValue(value=1.5).SerializeToString()
        named = _named("Topic", wrappers_pb2.DoubleValue)
        self.assertIs(self.guess([data], [wrappers_pb2.DoubleValue, named], topic="/a/b/Topic"), named)

    def test_note_in_read_output(self):
        R._GUESSED[("BAG_X", R.topic_dir("/a/b/Topic"))] = wrappers_pb2.DoubleValue
        self.assertIn("угадан по данным: google.protobuf.DoubleValue", R._guess_note("BAG_X", "/a/b/Topic")[0])


if __name__ == "__main__":
    unittest.main()
