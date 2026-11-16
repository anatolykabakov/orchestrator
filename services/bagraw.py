"""Топики, где в бэг ушла сырая C++-структура, а не protobuf: раскладка по заголовкам публикующей репы.

appware шлёт trivially copyable тип без ToProto копией памяти (base_impl_publisher.h, последняя
ветка) — protobuf-разбор таких кадров падает. Здесь раскладка полей повторяет C++ (aarch64, A72:
естественное выравнивание, конец структуры добит до её выравнивания); вариант выбирается по длине
кадра — у разных версий репы структура разной длины. Кадр, который по длине подошёл, но не
похож на структуру (bool не 0/1), не декодируется: пусть разбирает protobuf (после перевода
топика на POD adas-spec там будет protobuf).

`/navigation/DaDebug` — atom::navigation::DaDebugSnapshot (navigation,
src/da_acc_state_machine/include/atom/navigation/da_debug_snapshot.hpp и вложенные
DaGateDiagnostics/HmiConditions — assistant_io.hpp, VehicleControlsStatus — types.hpp,
CanOutput — can_output.hpp, LanesDetected — DAStateMachine.h). Ветка rides (81dacd906, 4a7734a):
в LanesDetected есть centerLineHeading → 240 байт; eebca02 / feature/aw — без него → 232.
"""

from __future__ import annotations

import struct

# тип → (struct-код, размер, выравнивание)
_PRIM = {
    "bool": ("?", 1, 1),
    "u8": ("B", 1, 1),
    "i32": ("i", 4, 4),
    "u32": ("I", 4, 4),
    "u64": ("Q", 8, 8),
    "f32": ("f", 4, 4),
    "f64": ("d", 8, 8),
}


def _layout(fields) -> tuple[list[tuple[str, str, int]], int, int]:
    """[(имя, тип | [поля вложенной]), ...] → ([(путь, тип, смещение)], размер, выравнивание)."""
    out, off, align = [], 0, 1
    for name, typ in fields:
        if isinstance(typ, list):
            sub, size, a = _layout(typ)
            off = (off + a - 1) // a * a
            out += [(f"{name}.{p}", t, off + o) for p, t, o in sub]
        else:
            _c, size, a = _PRIM[typ]
            off = (off + a - 1) // a * a
            out.append((name, typ, off))
        off += size
        align = max(align, a)
    return out, (off + align - 1) // align * align, align


_GATES = [
    (n, "bool")
    for n in (
        "vehicle_state_drive_normal",
        "gear_is_drive",
        "sensors_ok",
        "chassis_ok",
        "body_closed",
        "belt_fastened",
        "epb_released",
        "ibs_ok",
        "aps_idle",
        "trigger_ibs_system_status",
        "trigger_driver_torque",
        "trigger_vlc_error",
        "trigger_cdd_error",
        "trigger_eps_lca_request",
        "trigger_vlc_unavailable",
        "trigger_vehicle_state",
        "trigger_belt_invalid",
        "trigger_gear_invalid",
        "trigger_brake_invalid",
        "trigger_wheels",
        "trigger_steering",
        "trigger_acu",
        "trigger_speed_implausible",
        "trigger_speed_invalid",
        "trigger_standstill_invalid",
        "trigger_pedal_invalid",
    )
]
_HMI = [
    (n, "bool")
    for n in (
        "aod_target_is_da_function_available",
        "aod_target_is_da_function_inhibit",
        "hud_is_not_active",
        "hud_menu_target_is_da",
        "hud_menu_target_is_da2",
        "hud_menu_target_is_acc",
        "hud_menu_target_is_acc2",
        "hud_is_on_but_menu_is_off",
        "suggest_acc_function",
        "can_control_speed",
    )
]
_CONTROLS = [("timestamp_us", "u64"), ("lon_active", "bool"), ("lat_active", "bool")]
_CAN = [
    ("timestamp_us", "u64"),
    ("has_lateral_cmd", "bool"),
    ("ADCU_LCAEPSControlAct", "u8"),
    ("ADCU_LatCtrlFaultSts", "u8"),
    ("ADCU_EPSSterAngTarValReq", "f32"),
    ("ADCU_EPSSterAngSpdReq", "i32"),
    ("has_longitudinal_cmd", "bool"),
    ("ADCU_ACC_Ax_Req", "f64"),
    ("ADCU_ACC_ACCEL_Upper_Limit", "f64"),
    ("ADCU_ACC_ACCEL_Lower_Limit", "f64"),
    ("ADCU_ACC_JERK_Upper_Limit", "f64"),
    ("ADCU_ACC_JERK_Lower_Limit", "f64"),
    ("ADCU_ACC_DriveOff", "u8"),
    ("ADCU_ACC_StandstillReq", "u8"),
    ("ADCU_TargetGear", "u8"),
    ("ADCU_ACC_Mode", "u8"),
    ("ADCU_DA_Mode", "u8"),
    ("ADCU_ACCDA_DisplayMode", "u8"),
    ("ADCU_ACCDA_SYS_Failure", "u8"),
    ("ADCU_DA_SYS_Info", "u8"),
    ("ADCU_ACC_SYS_Info", "u8"),
    ("ADCU_ACCDA_HandsOFF_Warning", "u8"),
    ("ADCU_ACCDA_HandsOFF_WarningSts", "u8"),
    ("ADCU_DA_TakeOver_Warning", "u8"),
    ("ADCU_ACCDA_AutomaticStartReminder", "u8"),
    ("ADCU_HazardLampReq", "u8"),
    ("ADCU_VibrationReq", "u8"),
]


def _lanes(heading: bool):
    f = [
        ("leftLineDetected", "bool"),
        ("rightLineDetected", "bool"),
        ("centerLineDetected", "bool"),
        ("cipvLineDetected", "bool"),
        ("centerLineOffset", "f64"),
        ("closestLineDistance", "f64"),
    ]
    if heading:
        f.append(("centerLineHeading", "f64"))
    return f + [("marking_detection_time_", "f32")]


def _snapshot(heading: bool):
    return [
        ("timestamp_us", "u64"),
        ("da_status", "u8"),
        ("acc_status", "u8"),
        ("da_sys_info", "u8"),
        ("acc_sys_info", "u8"),
        ("display_mode_sts", "u8"),
        ("gates", _GATES),
        ("hmi", _HMI),
        ("current_select_driving_function", "u8"),
        ("controls", _CONTROLS),
        ("can", _CAN),
        ("lanes", _lanes(heading)),
        ("cipv_exists", "bool"),
        ("cipv_distance_m", "f64"),
        ("vehicle_speed_kmh", "f64"),
        ("target_speed_kmh", "f32"),
        ("time_gap", "u8"),
        ("hod_heating_sts", "u8"),
        ("dms_level", "u8"),
        ("turn_switch", "u8"),
        ("tsr_on_off_sts", "u8"),
        ("tsr_auto_speed_sts", "u8"),
        ("tsr_recognized_speed_kmh", "u32"),
        ("vehicle_signal_count", "u32"),
        ("vehicle_signal_age_ms", "u32"),
    ]


def _variants(*defs):
    out = {}
    for label, fields in defs:
        lay, size, _a = _layout(fields)
        out[size] = (label, lay)
    return out


# суффикс топика → {длина кадра: (метка версии, раскладка)}
RAW = {
    "navigation/DaDebug": _variants(
        ("navigation rides (LanesDetected.centerLineHeading)", _snapshot(True)),
        ("navigation eebca02/feature-aw", _snapshot(False)),
    ),
}


def layout_for(topic: str) -> dict | None:
    t = topic.rstrip("/")
    return next((v for k, v in RAW.items() if t.endswith(k)), None)


def decode(variants: dict, data: bytes) -> dict | None:
    """Кадр → плоские поля (`gates.body_closed`, `can.ADCU_DA_Mode`, …) + `_layout` — по какой
    версии разобран. None — длина не та или кадр не похож на структуру."""
    v = variants.get(len(data))
    if not v:
        return None
    label, lay = v
    out: dict = {}
    for path, typ, off in lay:
        code, _size, _a = _PRIM[typ]
        if typ == "bool":
            b = data[off]
            if b > 1:
                return None  # не структура этой раскладки
            out[path] = bool(b)
        else:
            val = struct.unpack_from("<" + code, data, off)[0]
            out[path] = round(val, 6) if typ in ("f32", "f64") else val
    out["_layout"] = label
    return out
