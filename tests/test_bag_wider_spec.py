"""Схема бэга старее прошивки (04.12: mono_ts_us в Imu с adas-spec 1.28.0, в params.json бэга — 1.24.2): читатель берёт
установленный adas_spec, если тот же тип там шире и совместим, иначе — схему бэга."""

import importlib.util
import unittest
from unittest import mock

from orchestrator.core.services.bags import read as R

HAVE_PB = importlib.util.find_spec("google") is not None and importlib.util.find_spec("google.protobuf") is not None
if HAVE_PB:
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    F = descriptor_pb2.FieldDescriptorProto


def _cls(pkg_file: str, inner_fields: list, outer_extra: list | None = None):
    """t.Outer { Inner imu = 1; …outer_extra }, t.Inner { …inner_fields } в своём пуле."""
    fdp = descriptor_pb2.FileDescriptorProto(name=pkg_file, package="t", syntax="proto3")
    inner = fdp.message_type.add(name="Inner")
    for name, num, typ in inner_fields:
        inner.field.add(name=name, number=num, type=typ, label=F.LABEL_OPTIONAL)
    outer = fdp.message_type.add(name="Outer")
    outer.field.add(name="imu", number=1, type=F.TYPE_MESSAGE, type_name=".t.Inner", label=F.LABEL_OPTIONAL)
    for name, num, typ in outer_extra or []:
        outer.field.add(name=name, number=num, type=typ, label=F.LABEL_OPTIONAL)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(fdp)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("t.Outer"))


OLD = [("timestamp", 1, F.TYPE_UINT64)] if HAVE_PB else []
NEW = OLD + [("mono_ts_us", 2, F.TYPE_UINT64)] if HAVE_PB else []


@unittest.skipUnless(HAVE_PB, "нет protobuf")
class WiderSpecTest(unittest.TestCase):
    def test_nested_new_field_reads_with_installed(self):
        bag, inst = _cls("bag.proto", OLD), _cls("inst.proto", NEW)
        with mock.patch.object(R, "_messages", return_value={"t.Outer": [inst]}):
            cls = R._wider_installed(bag.DESCRIPTOR)
        self.assertIs(cls, inst)
        raw = inst(imu={"timestamp": 5, "mono_ts_us": 7}).SerializeToString()
        self.assertEqual(R.flatten(cls.FromString(raw))["imu.mono_ts_us"], 7)

    def test_same_or_incompatible_keeps_bag_schema(self):
        bag = _cls("bag.proto", OLD)
        same = _cls("same.proto", OLD)
        clash = _cls("clash.proto", [("timestamp", 1, F.TYPE_DOUBLE), ("mono_ts_us", 2, F.TYPE_UINT64)])
        for inst in (same, clash):
            with mock.patch.object(R, "_messages", return_value={"t.Outer": [inst]}):
                self.assertIsNone(R._wider_installed(bag.DESCRIPTOR))
        with mock.patch.object(R, "_messages", return_value={}):
            self.assertIsNone(R._wider_installed(bag.DESCRIPTOR))


if __name__ == "__main__":
    unittest.main()
