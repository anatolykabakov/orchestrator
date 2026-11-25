---
name: bag-analysis
description: Отладка поведения машины по реальному проезду (bag). В оркестраторе — инструменты orcbags (bag_find/bag_topics/bag_fetch/bag_read/bag_grep/bag_stats): скачать только нужные топики и окно, прочитать и найти кадры по условию. Ниже — ручные пути для человека: Путь А — офлайн: скачать бэг (smart-bag-downloader), прочитать топик через player_api_py, построить график траектории/IMU. Путь Б — прогнать граф узлов через replay (свой пакет) → .rrd/.csv, gdb-отладка по кадру, пофреймовый лог, PDF-отчёт по скринам. Для любых needs-bag / «посмотреть что на беге» задач.
---


# В оркестраторе: инструменты orcbags (бери их, а не скрипты из частей А/Б)

Бэг — 3–7 ГБ, целиком не качаем: только нужные топики и окно (десятки секунд — единицы МБ).

1. **Найти бэг и момент.** Имя `BAG_YYYY_MM_DD_HH_MM_SS` и время — из тикета/комментов (UTC).
   `bag_find(name=…)` — машина, начало/конец, длительность. Нет имени — `bag_find(since, until, vehicle)`.
   **Сборка бэга — сначала `bag_build(bag)`**: коммит adcu_soc_sw с доказательствами (снимок versions_adas
   до начала бэга в текущем сеансе ПО; meta в каталоге бывает от следующей установки), ключевые топики,
   включённые ноды, ветки коммита. Вручную по meta/logs — только если он пишет «не точно».
2. **Что есть в бэге** — `bag_topics(bag, filter=…)` (без скачивания): LMB — `LocalMapBuilder/*`,
   вход J3 — `objects/VisionLaneMarkList`, поза — `Localization/FusedOdometry`, DA — `DALane*`,
   `/metrics/features/acc_da`, шасси — `ChassisPacket`, IMU — `imu/Imu`.
3. **Скачать окно** — `bag_fetch(bag, topics="a,b,c", t0="10:30:25", t1="10:30:42")` (+10 с запаса).
   Время — UTC «ЧЧ:ММ:СС.ммм» в день бэга, «+195» — секунды от ПЕРВОГО сообщения бэга (не от
   имени: имя ≠ старт), или epoch. Повторно скачанное не качается.
4. **Сначала сводка** — `bag_stats(bag, topic, fields, t0, t1)`: min/max, наибольший скачок и когда,
   дыры во времени. Так видно, где смотреть.
   Колебания (руль, рыскание, ускорение) — `band="0.2-3"`: доминирующая частота в полосе, амплитуда,
   доля мощности. Окно — на сам эпизод (10–30 с, не меньше двух периодов нижней частоты): на длинном окне
   медленные повороты по дороге забирают мощность и пик теряется. Сравнивая сборки — одна полоса и
   окна одинаковой длины.
   Такт нод — `period="timestamp_us"` (поле времени ADCU в сообщении, не время записи бэга),
   `nominal_ms` — номинал (Control 10, ACCPlanner 20): перцентили, гистограмма вокруг номинала,
   пропуски и пачки в минуту. Сравнивая сборки — те же окна и тот же номинал.
   Здоровье нод — `bag_nodehealth(bag, node, t0, t1)`: без node — какие ноды не в норме; с node — пропуски
   тиков и их доля, dropped/conflated, p95 и максимум колбэков за окно. Маски NodeHealth вручную не нужны.
   Состояния DA/ACC: текст переходов — `DADebugMessages` (редкий, только на переходах: окно в секунды бывает
   пустым — ищи `bag_grep` по всему бэгу, не делай вывод «топика нет»); покадрово — `navigation/DaDebug`
   (статусы, gates, CAN-запрос, лидер, скорость).
5. **Кадры** — `bag_read(bag, topic, t0, t1, fields="host_line[*].curve_info.poly_coeff.const_coeff",
   every=3)`. Поля плоские (`a.b[0].c`), маски со `*`; сначала прочитай 1 кадр без fields — увидишь
   имена полей. Типы сообщений бэг несёт сам (params.json) — декод точный для его версии.
6. **Поиск** — `bag_grep(bag, topic, where="abs(d('host_line[1].curve_info.poly_coeff.const_coeff'))>0.3",
   fields=…)`: `f('поле')` — значение, `d('поле')` — изменение с прошлого кадра.
   Плавный дрейф по кадру не ловится — сравни окна через stats/read.
7. **Вход против выхода.** Главная развилка: «вход (J3) уже кривой» или «вход нормальный, а выход
   узла (LMB) ушёл». Читай оба топика на одних и тех же моментах и называй числа и времена.
   Вывод в тикет/анализ — с временами UTC и значениями полей, не «похоже».
8. **Сравнение сборок (A/B, регресс).**
   - Сборку каждого бэга подтверди данными, не только метаданными (рунбук репы: сеанс ПО, набор топиков).
   - Участки сопоставимые: тот же режим (функция активна), близкая скорость (±10 км/ч), похожая дорога
     (кривизна). Сначала найди такие окна в ОБЕИХ сборках (`bag_read every=…` по скорости и статусу),
     потом сравнивай. Разная скорость — разная динамика: такое сравнение не доказывает ничего.
   - Не одна пара: 2–3 бэга или окна на сторону; метрика — одна и та же для обеих (размах/период
     колебаний, число событий на минуту активной функции, p95), в таблицу «A | B».
   - Симптом из тикета посчитай и в «хорошей» сборке: «в B колеблется» без числа для A — не регресс.

# Разбор проезда по бэгу — вручную (для человека)

**Зачем:** пришла жалоба на поведение машины (например «локализация скачет», «DA отключился»,
«полоса уехала») — нужно открыть реальную запись проезда (bag) и посмотреть, что физически
происходило на нужных топиках в момент жалобы. Это не юнит-тест и не симуляция — это разбор
настоящих данных с машины.

Окно времени — из тикета (bag-navigator даёт имя бэга `BAG_YYYY_MM_DD_...`, машину и
UTC-таймстемп) или из `docs/testing/cases/registry/lmb_cases.json`, если кейс уже заведён.

Два пути, часто вместе: **часть А** (ниже) — офлайн-чтение топиков питоном (быстро увидеть сырьё/
скачки). **Часть Б** (в конце) — прогон графа узлов через `replay` + gdb + пофреймовый лог + PDF-
отчёт, когда надо смотреть выход своего узла и его внутреннее состояние по кадрам.

## 1. Окружение

```bash
python3 -m venv venv
source venv/bin/activate
pip install --extra-index-url https://nexus.adas.e-kama.com/repository/adas-pypi/simple/ \
    adas-spec player-api-py matplotlib
```

`adas-spec` — proto-классы сообщений. `player-api-py` (импортируется как `player_api_py`) — чтение
`.bin`-бэгов. `matplotlib` — для графиков в шаге 4.

## 2. Скачать бэг

```bash
git clone git@gitlab.int.e-kama.com:adas/software/dms/smart-bag-downloader.git
cd smart-bag-downloader
uv venv --python /usr/bin/python3.10
uv pip install -e .
```

**Весь бэг по имени** (если бэга ещё нет на диске):
```bash
python download_bags_helium.py --full-bag --bag-name=BAG_2026_09_11_14_32_52 --car-name=pt-1011
```

**Только один топик** (бэг уже разархивирован где-то рядом, нужен лишь конкретный топик —
быстрее и легче, чем тянуть весь тар):
```bash
python download_bags_helium.py --topic=/engineering/adcu/debug/ZMQ/imu/Imu --bag-name=BAG_2026_09_11_14_32_52 --car-name=pt-1011
```

Бэг ложится в `/bags_helium/BAG_2026_09_11_14_32_52/` (или `/mnt/nvme{1,2,3}/bags_helium/...`) —
каталог с подкаталогами-топиками и `params.json` в корне (без него `BinaryBag` не откроется).

## 3. Прочитать топик — минимальный скрипт

Имя топика **не угадывать** и не собирать по имени proto-класса — в бэге это реальные
`/engineering/adcu/debug/ZMQ/...` пути движка, они не обязаны совпадать с «каноническим» путём
proto-пакета. Сначала смотрим, что реально есть в бэге:

```python
import player_api_py as p
p.disable_logging()
bag = p.BinaryBag("BAG_2026_09_11_14_32_52", "/bags_helium/")
for t in bag.get_topics():
    if "imu" in t.lower():
        print(t)
```

Дальше читаем найденный топик и декодируем нужным proto-классом:

```python
import player_api_py as p
from adas_spec.vehicle.atom.adcu.imu_pb2 import Imu

p.disable_logging()
bag = p.BinaryBag("BAG_2026_09_11_14_32_52", "/bags_helium/")
topic = "/engineering/adcu/debug/ZMQ/imu/Imu"   # имя из bag.get_topics(), см. выше

for read_ts, pub_ts, data in bag.single_type_generator(topic):
    msg = Imu.FromString(data)
    print(pub_ts, msg.acc.x, msg.acc.y, msg.acc.z)
```

`single_type_generator`/`single_type_generator_by_ts` отдают кортеж `(read_ts, pub_ts, data)` —
`read_ts`/`pub_ts` это `datetime.timedelta`, `data` — уже готовые `bytes`, оборачивать не нужно.

Чтобы вырезать только окно тикета — **`topic_timestamps()` отдаёт `numpy.int64` наносекунды
эпохи, не `timedelta`** (`.total_seconds()` на них упадёт, сравнивать нужно числом):
```python
ts = bag.topic_timestamps(topic)                 # numpy.ndarray[int64], наносекунды
T0_ns, T1_ns = int(T0 * 1e9), int(T1 * 1e9)       # T0/T1 — эпоха-секунды из тикета
window = [t for t in ts if T0_ns <= t <= T1_ns]
for read_ts, pub_ts, data in bag.single_type_generator_by_ts(topic, window):
    ...
```

## 4. Осмысленный разбор — траектория + IMU

Строит график траектории по локализации и график акселерометра/гироскопа рядом — обычно по ним
сразу видно источник проблемы (скачок позы, выброс в IMU, разрыв во времени).

```python
import matplotlib.pyplot as plt
import player_api_py as p
from adas_spec.vehicle.atom.adcu.imu_pb2 import Imu
from adas_spec.vehicle.atom.adcu.localization_pb2 import EgoPoseFused

p.disable_logging()
bag = p.BinaryBag("BAG_2026_09_11_14_32_52", "/bags_helium/")

# имена — из bag.get_topics() (шаг 3), не из generate_topic()
pose_topic = "/engineering/adcu/debug/ZMQ/Localization/FusedOdometry"  # несёт proto EgoPoseFused
imu_topic = "/engineering/adcu/debug/ZMQ/imu/Imu"

xs, ys = [], []
for read_ts, pub_ts, data in bag.single_type_generator(pose_topic):
    pose = EgoPoseFused.FromString(data)
    xs.append(pose.position.x)
    ys.append(pose.position.y)

t_imu, acc_x, acc_y, acc_z = [], [], [], []
for read_ts, pub_ts, data in bag.single_type_generator(imu_topic):
    msg = Imu.FromString(data)
    t_imu.append(pub_ts.total_seconds())
    acc_x.append(msg.acc.x)
    acc_y.append(msg.acc.y)
    acc_z.append(msg.acc.z)

fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5))
ax1.plot(xs, ys)
ax1.set_title("Траектория локализации (EgoPoseFused)")
ax1.set_xlabel("x, м"); ax1.set_ylabel("y, м"); ax1.axis("equal")

ax2.plot(t_imu, acc_x, label="acc.x")
ax2.plot(t_imu, acc_y, label="acc.y")
ax2.plot(t_imu, acc_z, label="acc.z")
ax2.set_title("IMU — акселерометр")
ax2.set_xlabel("время, с"); ax2.legend()

fig.savefig("bag_analysis.png", dpi=120)
print("сохранено: bag_analysis.png")
```

Смотрим `bag_analysis.png`: разрыв/скачок в траектории сопоставляем по времени с выбросом на
графике IMU — так находится источник (плохой IMU-семпл, потеря одометрии, скачок позы и т.п.).

На этом разбор закончен — дальше по находке либо воспроизведённый баг описываем в тикете, либо
(для LMB) гоняем метрику через `pylocalmapbuilder`/`run_dataset.py`, см. [[lmb-requirements-driven-ticketfix]].


---

# Часть Б — прогон графа узлов через replay + gdb + отчёт (вручную: сборка, у агента прав нет)

То же «разобраться по бегу», но прогоняя **реальный граф узлов** (свой пакет) через `replay` на
бэге и глядя на выход/внутреннее состояние — когда офлайн-чтения топиков (часть А) мало.

Всё — в dev-контейнере (conan/toolchain там). `replay` гоняет граф узлов на bag и пишет rerun
(`.rrd`) и/или PlotJuggler (`.csv`).

## 1. Собрать свой пакет и запинить его в replay

Сначала собрать пакет узла (пример — LMB). Репо должно быть **чистым** (git-хук не экспортит dirty):

```bash
cd local_map_builder && git commit -am "..."         # версия берётся из git describe
conan create conan --build=missing -s build_type=Release -pr:a default
conan list "local_map_builder/0.4.*#*" --format=compact   # -> <ver>#<rrev>
```

Запинить в replay (conanfile **и** lock — иначе «not in lockfile»):

```bash
cd replay
sed -i 's#local_map_builder/<old>#local_map_builder/<ver>#' conan/conanfile.py
# в conan/conan.lock заменить строку local_map_builder/<old>#<oldrrev> на <ver>#<rrev>
```

## 2. Собрать replay

```bash
cd replay
conan install conan -of . -s build_type=Release -o "appware/*:enable_mqtt=True" \
  --build=missing --deployer=atom_assets --deployer-folder=config
cmake . -B build/Release -G Ninja \
  -DCMAKE_TOOLCHAIN_FILE=build/Release/generators/conan_toolchain.cmake -DCMAKE_BUILD_TYPE=Release
cmake --build build/Release --target replay
```

## 3. Запустить → .rrd / .csv

```bash
./build/Release/replay --bag-path /workspace/atom/bags/BAG_… \
  --start 0 --end 400 --rerun-out out/run.rrd --csv-out out/run.csv
```

- Какие узлы включены и их входы — `config/node_run_config.json` (напр. `"ldw": false` → колонки
  `sim/ldw/*` в CSV пустые; это настройка, а не пустой выход LMB).
- `.rrd` смотреть в rerun-вьювере; `.csv` — `pandas.read_csv` / PlotJuggler.

### pyreplay (питоном, тот же граф)

Собрать с `-o "replay/*:build_python_bindings=True" -DBUILD_PYTHON_BINDINGS=ON`, цель `core`.

```bash
export PYTHONPATH="$PWD/build/Release:$PYTHONPATH"
python scripts/analyze_bag.py /workspace/atom/bags/BAG_… -o out --sim
```

## 4. От скриншота рерана к кадру: маппинг времени

Баг виден на скрине рерана → нужно попасть ровно в тот кадр в коде.

- В реране снизу `stable_time` = **секунды since Unix epoch** (`set_time_timestamp_secs_since_epoch`),
  рисуется как UTC-дата. Это и есть таймстемп сообщения. Внутренний `ts_ms_` эстиматора =
  `observations.timestamp_ms` = **epoch-мс** (`stable_time × 1000`). Условие брейка/лога —
  по `observations.timestamp_ms == <epoch_ms>`.
- **НЕ считай offset от имени бэга.** `BAG_2026_10_29_08_38_21` ≠ точное время первого сообщения
  (у меня было смещение ~3.5с → окна `--start/--end` промахивались мимо кадра). Вместо этого:
  впиши LANEDIAG-лог (раздел 5), который печатает И epoch-`ts_ms_`, И time-of-day — прогони,
  найди строку по времени со скрина, возьми оттуда **точный epoch-мс**.

## 5. Пофреймовый лог в коде — первый инструмент (LANEDIAG/CAPFIRE)

Прежде чем лезть в gdb — впиши временный лог прямо в узел/эстиматор. Даёт **ряд по кадрам**
(видно, КОГДА борт разошёлся и восстановился ли), точные epoch-мс плохих кадров и культпритов.
Детерминирован, не зависит от оптимизатора/strip — часто этого достаточно, gdb не нужен.

```cpp
// в estimate(), перед return: J3-вход vs выход, ключ — time-of-day чтобы матчить stable_time
const std::uint64_t sod = ts_ms_ % 86400000ULL;
std::fprintf(stderr, "LANEDIAG %02d:%02d:%06.3f j3R=%d/%.2f outR=%.2f w=%.2f mR=%d rjR=%llu\n",
  int(sod/3600000), int(sod/60000%60), (sod%60000)/1000.0,
  obs.current_lane.right.line.isValid(), obs.current_lane.right.line.a0(),
  x_(D)-0.5*x_(W), x_(W), right_measured_, (unsigned long long)right_reject_since_ms_);
```

Пересобрать пакет (раздел 1) + replay, прогнать узкое окно, грепать:

```bash
./build/Release/replay --bag-path … --start 215 --end 234 2>&1 | grep LANEDIAG
```

По ряду сразу видно развилку: «J3 даёт борт, а выход его потерял» (баг эстиматора) vs «J3 сам
кладёт борт криво» (баг входа). «Софт-брейк» на условии — просто `if (cond) std::fprintf(...)`
в нужной ветке (напр. печать объекта, который сработал) — то же, что брейк gdb, но без strip-боли.
Убрать логи после отладки.

## 6. gdb с условным брейком — для глубокого состояния одного кадра

Когда нужны ковариация/innov/живые структуры в точке — gdb. Грабли, на которые напоролся:

**(a) Чтобы читать локали кода ЗАВИСИМОСТИ (напр. EKF внутри `local_map_builder`, слинкованного в
replay) — мало собрать Debug сам replay.** В Release-пакете локалей нет вообще: gdb пишет
`No symbol table info available` / `Scope contains no locals`. Форс `-O0 -g` через
`tools.build:cxxflags` на Release-пакете DWARF-локали **не вернул** (Release стрипает). Рабочий
чистый путь — собрать Debug и пакет, и потребителя, разведя build_type по пакетам (ABI совместим:
conan Debug не включает `_GLIBCXX_DEBUG`):

```bash
# 1) Debug-пакет зависимости
cd local_map_builder
conan create conan/conanfile.py --build="local_map_builder/*" -s build_type=Debug -o build_testing=False
# 2) replay в Debug, который его подхватит; остальные депы — Release
cd ../replay
conan install conan/conanfile.py --lockfile=conan/conan.lock \
  -s build_type=Release -s "&:build_type=Debug" -s "local_map_builder/*:build_type=Debug" --build=missing
cmake -S . -B build/Debug -DCMAKE_TOOLCHAIN_FILE=$PWD/build/Debug/generators/conan_toolchain.cmake \
  -DCMAKE_BUILD_TYPE=Debug
cmake --build build/Debug -j"$(nproc)" --target replay
```

**(b) gdb-скрипт клади в shared-путь** (`replay/out/…`). Хостовый `~/.claude/...` внутри контейнера
НЕ виден (шарится только `/home/anatoly/atom`↔`/workspace/atom`) — `-x` молча ничего не делает.

**(c) Брейк по имени функции, условие — в `commands`, не в `break … if`.** `break file.cpp:NN`
до загрузки CU даёт `No source file named …` → pending=N в batch → брейк не ставится, прогон
улетает. А `break FUNC if observations…` падает `No symbol "observations"` (на этапе установки нет
фрейма). Рабочий паттерн — условие внутри `commands` (вычисляется в момент попадания):

```gdb
set pagination off
break atom::localmapbuilder::EkfLaneEstimator::estimate
commands
  silent
  if observations.timestamp_ms != 1793263325289
    continue
  end
  printf "HIT ts=%lu nobj=%lu\n", observations.timestamp_ms, objects.objects.size()
  print objects.objects      # весь вектор структур — libstdc++ pretty-printer; лучше, чем сырой Eigen
  print x_                   # состояние (Eigen печатается многословно, но читается)
  continue
end
run --bag-path /workspace/atom/bags/BAG_… --start 222 --end 232 --rerun-out out/tmp.rrd
quit
```
```bash
gdb -batch -nx -x out/gdbcmd.txt ./build/Debug/replay > out/gdbout.txt 2>&1
```

**(d) Окно должно включать кадр И прогрев.** Граф поднимается ~2-3с (подписки) прежде чем estimate
впервые вызовется — старт за несколько секунд до цели, цель бери по epoch-мс из LANEDIAG, не из
offset-арифметики.

**(e) Eigen в gdb** без pretty-printer: fixed-size (`Point2D`) — данные в `m_storage.m_data.array`,
dynamic (`VectorXd`) — указатель `m_storage.m_data`. `*x_.m_storage.m_data@5` ломается об Eigen-
перегрузки `operator*` — печатай целые структуры (`print objects.objects`), не сырую память.

**(f) Диск/conan-кэш.** `~/.conan2/p/b` раздувается до сотен ГБ; чистить
`conan cache clean "*" --build --temp --source`. «No space left on device» от inotify-watch — это
лимит watch'ей/отдельный маунт, не обязательно диск (проверь `df -h /`).

## 7. Лог на публикации узла (когда выход не достать иначе)

Если поток не тапается/не в csv/.rrd не парсится — лог прямо на публикации в узле; через
`logger().LogInfo()` (нужен `"log_level": "INFO"` в развёрнутом
`config/share/atom/local_map_builder/lmb.json`) или `std::fprintf(stderr, …)` (виден всегда):

```cpp
int nvalid = 0;
for (const auto& h : lane_mark_list_pod.host_line)
    if (h.confi > 50 && h.curve_info.x_to_end > 1.0F) ++nvalid;
std::fprintf(stderr, "LMBOUT ts=%llu hostvalid=%d\n", lane_mark_list_pod.timestamp, nvalid);
```

## 8. PDF-отчёт по скринам/кадрам

Когда разбор по скриншотам рерана надо отдать человеку — собери PDF: HTML со встроенными скринами
+ таблица на кадр (что видно / вход J3 / выход LMB / механизм), затем headless-Chrome в PDF.
Инструменты на хосте: `google-chrome`, `pdftoppm` (проверка), `reportlab`/`matplotlib` (графики).

- **Скрины встраивай base64-data-URI** (`data:image/png;base64,…`), не `file://` — не упрёшься в
  доступ к ФС/CSP. 9 PNG ≈ 5–6 МБ HTML, норм.
- **Каждый кадр — карточка** `page-break-inside:avoid` + `page-break-after:always` (один скрин = одна
  страница). Для кириллицы шрифт `'DejaVu Sans'`.
- **Числа — из LANEDIAG** (раздел 5): на кадр печатай вход J3 (смещения бортов) против выхода LMB
  (смещения, ширина, measured/gated-флаги) — это и есть доказательная часть «что видно».
- **Порядок — хронологический по bag-времени**, подпиши каждый именем png-файла, чтобы человек
  сматчил со своими скринами.

```python
# mkpdf.py — кладёт HTML в shared-путь, затем Chrome печатает PDF
import base64, os
def img(p): return "data:image/png;base64,"+base64.b64encode(open(p,"rb").read()).decode()
frames=[dict(png="…/shot.png", t="08:42:06.0",
             visual="правый борт LMB в середину (+0.99), J3-правый на краске (−0.55)",
             j3="L=+3.37 R=−0.55", lmb="L=+2.99 R=+0.99 w=2.0 mR=0", mech="cap→offset-гейт лочит")]
# …собрать HTML: <style> с page-break + DejaVu; на кадр <img src=img(png)> + таблица…
open("/workspace/atom/replay/out/diag.html","w").write(html)
```
```bash
google-chrome --headless --disable-gpu --no-sandbox --no-pdf-header-footer \
  --print-to-pdf=out/report.pdf "file:///…/diag.html"
pdftoppm -png -f 2 -l 2 -r 60 out/report.pdf /tmp/chk   # глазами проверить страницу
```

Проверяй рендер (`pdftoppm` → PNG → посмотреть): легко перепутать левый/правый борт и сторону
поворота — визуал сверяй с LANEDIAG-числами (`+y` = влево; борт у ±0.5 ≈ середина дороги).

## Воспроизводимость vs рерран

Рерран **stateful** и зависит от драйвера входов: бинарь (bag-player + таймер) и pyreplay
(publish_raw + ручной степ) при одном коде могут давать разный результат. Для сравнения выхода
по кадрам — pyreplay с tap'ом (`replay.pop_messages()`), но учти: `TapNode` тапает только
настроенные топики (odom/localization/feature-debug + `lane_observations_topic`); если нужного
нет — добавь подписку в `TapNode` или лог в узле (раздел 5). Чтение `.rrd` из питона —
`rerun-sdk==<той же версии>` с `rerun.dataframe.load_recording`.

## Грабли из задач

- Если debug-поле в бэге всегда дефолтное (false/0), не делай вывод о значении сигнала: сначала проверь, есть ли поле в protobuf-спеке топика и заполнено ли оно в конверсии (для DaDebug — adas-spec DaDebugSnapshot и conversions.cpp в navigation) — несопоставленное поле выглядит как настоящее значение. (ADAS-54775)
- В кросс-корреляции двух периодических сигналов сдвиг на полпериода и смена знака неотличимы: прежде чем утверждать «X отстаёт от Y на N мс», проверьте, что |lag| меньше половины периода, и сверьте знак связи со знаковыми соглашениями в коде (что куда подставляется), а не с интуицией о причинности. (ADAS-54813)
- В стенде replay бег — такая же регистрируемая нода-источник (роль ISource: ведёт симуляционные часы и сообщает о конце), как tap/rerun/plotjuggler/vehicle_sim/scenario_driver; любой новый источник данных или сценарий оформляется нодой-источником, а не отдельным циклом в обходе стенда. (ADAS-55182)
