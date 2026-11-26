#!/usr/bin/env bash
# verify-гейт appware: общий _conan.sh (conan build с тестами + ctest), но без тестов, которым нужен MQTT-брокер
# (в контейнере демона его нет — 49 тестов падали на любой правке, даже в доках):
#   *Broker*, MqttTopicTap, AccessibleMqttFixture, TopicTapIntegration, параметры /MQTT и (MQTT, …) — брокер
#   на 1883 (46 тестов из ~1800); ZmqDropOldestTest/TCP_ZMQ — тайминги TCP под нагрузкой сборки.
# Эти тесты проверяет CI appware (там брокер есть).
exec bash "$(dirname "$0")/_conan.sh" \
  -E 'Broker|MqttTopicTap|AccessibleMqttFixture|TopicTapIntegration|/MQTT|\(MQTT|ZmqDropOldestTest.*TCP_ZMQ'
