---
name: clean-arch
description: Проектирует структуру C++-модулей по чистой архитектуре — слои, правило зависимостей, порты/адаптеры, инъекция зависимостей, тестируемость. Use when проектируешь новый модуль/класс, разбиваешь систему на части, подключаешь IO/внешние зависимости или код становится нетестируемым.
license: MIT
metadata:
  version: "1.0.0"
  triggers: архитектура, дизайн, слои, интерфейс, зависимости, DI, порты, адаптеры, тестируемость
---

# Clean Architecture для C++17-модулей

Цель: модуль, который тестируется без моков/файлов/сети, и где смена источника данных (сенсор →
файл → сеть) не трогает логику. Сквозной пример — реальная структура `local_map_builder` (LMB):
`ILocalMapService`/`LocalMapService` как юзкейс, `IEgoLaneEstimator` как порт зависимости,
`LocalMapNode` как адаптер к ZMQ/appware.

## 1. Раздели на домен и адаптеры — правило зависимостей

Зависимости направлены ВНУТРЬ: адаптеры знают про домен, домен про адаптеры — никогда.

```
[ адаптеры: ZMQ-узел, pybind11, файл/бэг ]    ← знает про домен
            ↓ реализует интерфейсы
[ домен: Pose/LaneObservations/LocalMap, алгоритмы оценки полосы/TLR/TSR ]  ← не знает НИЧЕГО снаружи
```

Доменные объекты — простые значения, без IO внутри:
```cpp
struct Pose { uint64_t timestamp_ms; double x, y, yaw; bool is_valid; };
struct RoadLine { int id; PolyLine line; float confidence; };
struct RoadLane { RoadLine left, right; };
struct LaneObservations { uint64_t timestamp_ms; RoadLane current_lane; };
struct TrafficLightObservations { uint64_t timestamp_ms; std::vector<TrafficLight> lights; };
struct TrafficSignObservations { uint64_t timestamp_ms; std::vector<TrafficSign> signs; };

struct LocalMap {
    uint64_t timestamp_ms;
    std::optional<LaneObservations> lanes;
    std::optional<TrafficLightObservations> traffic_lights;
    std::optional<TrafficSignObservations> traffic_signs;
};
```

## 2. Объяви юзкейс и порты зависимостей в домене

Юзкейс — интерфейс `ILocalMapService`: что умеет домен, без упоминания ZMQ/JSON/файлов.
Внутри — зависимость `IEgoLaneEstimator` ТОЖЕ порт, потому что реализаций больше одной
(`HostLaneEstimator`/`LaneTracker`, взаимозаменяемы) и домен не должен знать, какая выбрана:

```cpp
class IEgoLaneEstimator {
public:
    virtual ~IEgoLaneEstimator() = default;
    virtual std::optional<RoadLane> estimate(const LaneObservations&, const Pose&) = 0;
    virtual void reset() = 0;
};

class ILocalMapService {
public:
    virtual ~ILocalMapService() = default;
    virtual void addPose(const Pose&) = 0;
    virtual void addLanes(const LaneObservations&) = 0;
    virtual void addTrafficLights(const TrafficLightObservations&) = 0;
    virtual void addTrafficSigns(const TrafficSignObservations&) = 0;
    virtual LocalMap buildMap() = 0;
};
```

**Не каждая зависимость — порт.** `TlrProcessor`/`TsrProcessor` — конкретные классы БЕЗ
интерфейса: реализация одна, подменять нечем, IO внутри нет. Порт заводится не «про запас на
будущее», а когда реализаций действительно больше одной или есть реальный IO за границей.

## 3. Реализуй юзкейс в домене

```cpp
class LocalMapService final : public ILocalMapService {
public:
    explicit LocalMapService(std::unique_ptr<IEgoLaneEstimator> estimator)
        : estimator_(std::move(estimator)) {}        // зависимость — через конструктор

    void addPose(const Pose& p) override { last_pose_ = p; }
    void addLanes(const LaneObservations& obs) override { pending_lanes_ = obs; }
    void addTrafficLights(const TrafficLightObservations& obs) override { pending_tl_ = obs; }
    void addTrafficSigns(const TrafficSignObservations& obs) override { pending_ts_ = obs; }

    LocalMap buildMap() override {
        auto lane = estimator_->estimate(pending_lanes_, last_pose_);   // чистая логика, без IO
        return LocalMap{
            pending_lanes_.timestamp_ms,
            lane ? std::make_optional(RoadLane{*lane}) : std::nullopt,
            tlr_.process(pending_tl_, last_pose_),
            tsr_.process(pending_ts_, last_pose_),
        };
    }

private:
    std::unique_ptr<IEgoLaneEstimator> estimator_;   // порт — две реализации
    TlrProcessor tlr_;                               // конкретный класс — одна реализация
    TsrProcessor tsr_;                               // конкретный класс — одна реализация
    Pose last_pose_{};
    LaneObservations pending_lanes_{};
    TrafficLightObservations pending_tl_{};
    TrafficSignObservations pending_ts_{};
};
```

## 4. Реализуй адаптеры снаружи

Адаптер знает про домен (реализует/вызывает его порты), домен про адаптер — нет. У LMB их
фактически два, на один и тот же `ILocalMapService`:

```cpp
// ZMQ-узел на машине: конвертит pod-сообщения в доменные типы и зовёт юзкейс
void LocalMapNode::OnOdom(const pod::EgoPoseFused& msg) {
    service_->addPose(ConvertPose(msg));
}
void LocalMapNode::OnVisionLaneMarkList(const pod::VisionLaneMarkList& msg) {
    service_->addLanes(ConvertLanes(msg));
    Publish(service_->buildMap());
}
```

```python
# pybind11-биндинг + разбор бэга (run_dataset.py): тот же порт, другой источник данных
service = lmb.PyLocalMapService(lmb.Config.load_from_json_file(cfg_path))
service.add_pose(to_pose(pose_sample))
service.add_lane(to_observations(lane_sample))
local_map = service.build_map()
```

Домен (`LocalMapService`) один и тот же в обоих случаях — меняется только то, что снаружи
поставляет `Pose`/`LaneObservations`.

## 5. Собери граф в одном месте (composition root)

Зависимости приходят через конструктор (`unique_ptr<IEgoLaneEstimator>`,
`unique_ptr<ILocalMapService>`), НЕ создаются внутри класса. У `LocalMapNode` два конструктора:
один собирает реальный `LocalMapService` из конфига, второй принимает уже готовый
`ILocalMapService` — это и есть точка подмены для тестов:

```cpp
LocalMapNode(AppContext& ctx, Config config);                                    // прод: из JSON
LocalMapNode(AppContext& ctx, std::unique_ptr<ILocalMapService> service, Config); // тест: подмена
```

## 6. Тестируй домен без моков, границу — фейком/моком

Юзкейс тестируется подачей данных без моков, подменяя только порт-зависимость:
```cpp
struct FakeEstimator final : IEgoLaneEstimator {
    std::optional<RoadLane> result;
    std::optional<RoadLane> estimate(const LaneObservations&, const Pose&) override { return result; }
    void reset() override {}
};
TEST(LocalMapService, BuildsMapFromEstimator) {
    auto estimator = std::make_unique<FakeEstimator>();
    estimator->result = RoadLane{};
    LocalMapService service(std::move(estimator));
    service.addPose(Pose{1, 0, 0, 0, true});
    EXPECT_TRUE(service.buildMap().lanes.has_value());
}
```
Адаптер (`LocalMapNode`) тестируется отдельно: домен подменяется gmock-моком `ILocalMapService`,
проверяется только конвертация pod↔домен и публикация — не алгоритм:
```cpp
class LocalMapServiceMock : public ILocalMapService {
public:
    MOCK_METHOD(void, addPose, (const Pose&), (override));
    MOCK_METHOD(LocalMap, buildMap, (), (override));
    // ...
};
auto mock = std::make_unique<testing::NiceMock<LocalMapServiceMock>>();
EXPECT_CALL(*mock, buildMap()).WillOnce(testing::Return(LocalMap{...}));
LocalMapNode node(ctx, std::move(mock), config);   // проверяем узел, не домен
```
Если тесту домена нужен настоящий файл/сеть/ZMQ — архитектура нарушена: вернись к шагу 2 и
вынеси зависимость в порт.

## Когда НЕ усложнять

Маленькая чистая утилита (хешмапа, фиттер) — уже домен без зависимостей: ей не нужны порты и DI.
Вводи слои в момент появления ПЕРВОЙ внешней зависимости ИЛИ второй взаимозаменяемой реализации
(как с `IEgoLaneEstimator`), не раньше — `TlrProcessor`/`TsrProcessor` выше остались конкретными
классами именно поэтому.

## Самопроверка перед сдачей

- [ ] Домен не `#include`-ит ничего про файлы/сеть/ZMQ/фреймворки?
- [ ] Порт объявлен в домене, а не в адаптере?
- [ ] Порт заведён там, где реализаций больше одной или есть реальный IO — не «про запас»?
- [ ] Зависимости входят через конструктор, не создаются внутри класса?
- [ ] Время/рандом — тоже инъекция (`Clock`/`function`), не прямой вызов?
- [ ] Домен тестируется без моков — фейк только на границе (порте)?
- [ ] Один класс — одна ответственность, название по роли (Service/Estimator/Processor/Node)?
- [ ] Нет синглтонов и глобального изменяемого состояния?

Если хоть один пункт не выполняется — поправь дизайн до сдачи.
