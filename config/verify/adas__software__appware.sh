#!/usr/bin/env bash
# verify-гейт appware: conan build с тестами + ctest, как общий _conan.sh, но без тестов, которым нужен
# MQTT-брокер (в контейнере демона его нет — 49 тестов падали на любой правке, даже в доках):
#   *Broker*, MqttTopicTap, AccessibleMqttFixture, TopicTapIntegration, параметры /MQTT и (MQTT, …) — брокер
#   на 1883 (46 тестов из ~1800); ZmqDropOldestTest/TCP_ZMQ — тайминги TCP под нагрузкой сборки.
# Эти тесты проверяет CI appware (там брокер есть). Метка flaky — исключена, как в _conan.sh.
set -euo pipefail
recipe=conan
[ -f conan/conanfile.py ] || recipe=.
conan build "$recipe" --build=missing -o "&:build_testing=True" -s build_type=Release
for d in build/Release build/release build; do
  if [ -f "$d/CTestTestfile.cmake" ]; then
    source "$(dirname "$0")/_ctest.sh"
    ctest_retry "$d" -j 4 -LE flaky \
      -E 'Broker|MqttTopicTap|AccessibleMqttFixture|TopicTapIntegration|/MQTT|\(MQTT|ZmqDropOldestTest.*TCP_ZMQ'
    exit $?
  fi
done
echo "verify: CTestTestfile.cmake не найден (build/Release, build/release, build) — тесты не прогнаны" >&2
exit 1
