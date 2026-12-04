---
name: appware-migration
description: >
  Detailed, build-and-verify methodology for migrating an existing ADAS function/node onto the
  modern stack — Appware (the C++17 node/messaging/execution framework), ADAS SPEC (the shared
  vehicle message types), and Conan packaging. Use when asked to migrate or port a function to
  Appware, move it off FreeTech BSW / Tinyware / a hand-rolled middleware, extract a function out of
  adcu_soc_sw into its own Conan package, replace manual ZMQ/MQTT clients or owned threads with
  Appware nodes, or adopt ADAS SPEC POD/proto types. Contains ready-to-adapt templates (node, project
  layout, CMakeLists.txt, conanfile.py, .gitlab-ci.yml). Targets C++17, GCC/Clang/MSVC, Conan + CMake.
---
> Копия скилла из adas/software/appware (.claude/skills/appware-migration, master dc414833) — референс пакета для
> AW-миграции нод atom_app. Источник истины — appware; обновлять копию из него, не править здесь.


# Migrating a function to Appware + ADAS SPEC + Conan

Your job is to move an existing ADAS function onto three things at once and land it on the **final
shape in one step**, then **build it, run it, and prove it works with tests**:

- **Appware** — every unit of logic becomes an `atom::aw::node::Node`; messaging, timers, threading,
  and lifecycle are the framework's, not yours.
- **ADAS SPEC** — the function speaks only shared vehicle types (`atom::can::bd::pod::BCM03`, the
  `VehicleAssist…` protobuf types) over topics, so it no longer depends on the BSW and runs on a laptop.
- **Conan** — the function ships as its own versioned package (`<name>/x.y.z@atom/stable`) instead of
  living inside `adcu_soc_sw` as in-tree sources or a submodule.

The canonical worked example is **AHB** (Adaptive High Beam): the migrated source is the standalone
`ahb` repo, and every template below is generalized from it. The full narrative lives in
`appware/docs/migration/Appware Migration User Guide.md`.

## Operating stance (read first)

This skill is **hands-on**. Unlike pure review/doc work, here you actively converge on a working,
tested package.

- **Build, run, and test what you produce — persistently.** After each meaningful change, configure,
  build, and run the tests. When something fails, read the compiler/linker/test output, understand the
  root cause, fix it, and rebuild. Loop until it is green. Do not declare the migration done on
  untested code.
- **Collaborate with the user on anything you can't do yourself.** You will hit things that need the
  user's environment or credentials — the Nexus/Conan remote login, a running MQTT broker
  (`mosquitto`), ADCU hardware, recorded `.bag` files, or a toolchain you don't have. **Ask the user
  to run the command and paste the output, and ask questions** whenever the build/runtime behavior is
  unclear. Treat the user as your build/run partner, not a spectator.
- **Diagnose, don't flail.** When a build breaks, form a hypothesis from the actual error before
  editing. Pair with the `modern-cpp` skill for the C++ correctness rules (UB, lifetimes, ODR,
  portability) — a clean compile is necessary but not sufficient; reason about correctness too.
- **Migrate in one shot, not in stages.** AHB migrated in three MRs and carried throwaway scaffolding
  (per-function adapters, hand-written mirror structs, a kept MQTT singleton). A function moving *now*
  must skip all of that and land on the final shape. If you see such scaffolding in an old branch,
  recognize it as transitional and delete it — never reproduce it.
- **Behavior-preserving & surgical.** The function's decision logic (e.g. a state machine) should come
  across essentially unchanged. What changes is the *boundary*: messaging, types, threading, lifecycle,
  packaging. Don't refactor the logic while moving it.
- **C++17**, GCC/Clang/MSVC, Conan + CMake. Don't introduce newer language features unless the project
  enables them.

## Drive the migration from the Appware docs & examples

There is no Jira ticket to satisfy here — **the Appware project's own documentation and the `ahb`
reference repo are the specification.** Read them first and follow the documented patterns rather than
inventing your own. The authoritative sources, in order of usefulness:

| Source | What you get from it |
|---|---|
| `appware/docs/migration/Appware Migration User Guide.md` | The full end-to-end migration narrative, before/after, the AHB history. **Start here.** |
| The standalone `ahb` repo | The reference implementation every template below is generalized from. |
| `appware/docs/getting-started/` | `using-as-dependency.md` (Conan consume), `building.md`, `installation.md` (Conan setup), `first-node.md`. |
| `appware/docs/tutorials/` | Runnable examples: 04 pub/sub, 06 multi-node app, 08 cross-protocol MQTT, 10 testing your node. |
| `appware/docs/architecture/` | `node-lifecycle.md`, `messaging.md`, `threading-model.md`, `overview.md`. |
| `appware/docs/user-guide/` | `nodes`, `publishers`, `subscribers`, `timers`, `logging`, `error-handling`, `health-monitor`. |
| `appware/configs/README.md` | `.cfg` syntax: MQTT broker address, forwarding/renaming/subscription routing rules. |
| `adas-spec` `README.md` + `include/adas_spec/utils/topic.h` | POD/proto generation, `GenerateTopic<T>()`. |

If the docs and the code disagree, trust the code and say so. If a documented pattern doesn't fit the
function, ask the user rather than guessing.

## Build, run, and test it (the commands)

Use these against the function's own repo (the `conan/` folder holds `conanfile.py`). Ask the user to
run any that need the Nexus remote or hardware you lack. **Redirect each build/test command's output
to a temp file** (`<cmd> > "$SCRATCH/build.log" 2>&1`) — Conan/CMake/compiler logs are large and
mostly noise. On success, report success plainly and move on; only when it fails do you open the log
and parse it (below).

```bash
# One-time Conan setup on a fresh machine (ask the user if unsure it's done):
conan config install git@gitlab.int.e-kama.com:adas/software/conan/conan-config.git -t git
conan atom:setup

# Build the package + tests and RUN the tests (skip_test=False actually executes them):
conan atom:install -t release
conan build conan -s build_type=Release -o build_testing=True -c tools.build:skip_test=False

# Re-run tests without rebuilding:
cd build/Release && ctest --output-on-failure
#   filter a subset:                ctest -R "<name>::SomeTest"
#   run the binary with gtest flags: ./tests/<name>_test_exe --gtest_filter='*StateMachine*'

# Build under AddressSanitizer when chasing a memory/lifetime bug:
conan build conan -s build_type=Debug -o use_asan=True -o build_testing=True -c tools.build:skip_test=False
```

When a build fails: open the log file and find the **first real error** (not the cascade after it) —
e.g. `grep -nE 'error:|FAILED|undefined reference|CMake Error' "$SCRATCH/build.log" | head` — map it
to a file:line, fix the cause, rebuild. Common migration failures: a signal type that doesn't exist in ADAS SPEC (add it
there); a header still pulling in BSW/`::adc23` types; a surviving mutex/thread; `transitive_headers`
/`PUBLIC` linkage missing so a consumer can't see a dependency's headers.

## Navigate the source with clangd (use the LSP, not grep)

When exploring the old function or the `ahb`/Appware/ADAS SPEC sources — finding a message type's
definition, every caller of a handler, what a node method resolves to — **prefer the clangd language
server over `grep`.** grep matches text and stumbles on overloads, templates, namespaces, and the
generated POD/proto types; clangd resolves them.

- Use the **`LSP` tool** on `.cpp`/`.h` files: `goToDefinition`/`goToImplementation`,
  `findReferences` (e.g. every use of a signal type you're replacing), `hover` (resolved type +
  doc), `documentSymbol`/`workspaceSymbol` (locate an ADAS SPEC type or a node method), and call
  hierarchy (`incomingCalls`/`outgoingCalls`).
- clangd needs `compile_commands.json`. The Appware repo ships a one-command dev environment:
  `just dev` builds every component through the checked-in `dev` preset and symlinks a complete
  `compile_commands.json` to the repo root (configuring manually? add
  `ln -sfn build/Release/compile_commands.json compile_commands.json`). Give the migrated repo
  the same setup by following the **`cpp-dev-env` skill** (checked-in CMake presets + justfile +
  root symlink from the justfile, never from `CMakeLists.txt`).
  Never bolt a developer-only option like `export_compile_commands` onto `conanfile.py` for this —
  the recipe is for packaging, and mutating options in `configure()` raises
  `Incorrect attempt to modify option` on Conan 2.
- **Ensure the tooling exists.** The clangd server and `bear` must be installed. If clangd isn't
  installed, the LSP returns nothing, or the compile database is missing/stale, **ask the user to
  help** install clangd/bear or (re)generate the database rather than falling back to grep.
- `grep` is still the right tool for **non-semantic** checks — notably the Step-3 verification that
  a token is *absent* (`std::thread|mutex|atomic|…`) after you delete what the framework now owns.

## The core model (internalize before touching code)

### The node & strand contract — and why there are no mutexes
Every `atom::aw::node::Node` gets its own `boost::asio::strand`. **All** of a node's callbacks —
subscription handlers, timer ticks, `RunAsync` — run serially on that strand, one at a time. Therefore
a migrated node has **no synchronization primitives at all**: no `std::mutex`, `std::shared_mutex`,
`std::atomic`, `std::condition_variable`, and no owned `std::thread`. A surviving mutex is a design
smell signalling state shared *across* nodes — that state must become a topic instead. Node-local
members are touched freely inside callbacks without locking.

### Lifecycle hooks — what goes where
The framework starts/stops your subscriptions and timers between the hooks; all four run on the node's
strand:
```
Construction → PreStart() → [start subs & timers] → PostStart() → { running }
Destruction ← PostStop() ← [stop subs & timers] ← PreStop() ← ┘
```
- **Constructor** — declare the node's I/O surface: create **all** Publishers, Subscriptions, and
  Timers (`CreatePublisher`, `CreateSubscription<T>`, `ScheduleTimer`). Registered, but they don't fire
  until after `PreStart`. No heavy/failing work here.
- **`PreStart()`** — one-time init before traffic flows: parse/load config, build internal state,
  `initiate()` the state machine, log a banner. Can fail and report via `logger()`.
- **`PostStart()`** — first work once messaging is live (seed publish, first `RunAsync`). Often empty.
- **`PreStop()`** — last chance before teardown; largely vestigial today. Keep fast.
- **`PostStop()`** — final cleanup only. **No async work** — the pool is stopping and it'll be aborted.
  The whole shutdown has a ~5 s budget.

### ADAS SPEC: POD vs proto, and `GenerateTopic`
Every message exists in two C++ forms:
- **POD** (`atom::…::pod::X`) — trivially-copyable struct, `ToProto()`/`FromProto()`. Carry over
  **ITC / ITC_ZMQ** (in-process / inter-thread): no serialization, no allocation.
- **Proto** (`atom::…::X`, a `google::protobuf::Message`) — `SerializeToString()`/`ParseFromString()`.
  Carry over **MQTT / TCP_ZMQ**: serialize to a `std::string` and publish/parse it.

`adas_spec::utils::GenerateTopic<T>()` (header `adas_spec/utils/topic.h`) returns the canonical topic
`std::string` from the proto descriptor; it accepts **either** the proto or the POD type. Idiom: topic
from the descriptor type, payload as the POD type — both name the same wire identity, e.g.
`GenerateTopic<atom::can::bd::BCM03>()` → `"/vehicle/atom/can/bd/BCM03"`.

**Output CAN topics carry the producing node's name as a suffix.** Several nodes can produce the
same output CAN frame (per the architecture: `ADCU_01` ← SEA + AHB, `ADCU_AEB_01` ← AEB + FCW,
`ADCU_APS_01` ← APS + DA), so a plain per-type topic could not tell producers apart. `ADCUBodyReq`
is produced by **AHB** today; per the architecture it will eventually also be produced by SEA, RCTA,
BLIS, DMS, DA, FCW, AEB and DIM. A node publishing an **output** CAN message uses
`GenerateTopic<Msg>() + "<NodeName>"` (e.g. `GenerateTopic<atom::can::et::ADCUBodyReq>() + "AHB"`).
Input CAN topics (and every non-CAN topic) stay unsuffixed.

### The FreeTech boundary in `adcu_soc_sw` is split by direction

Do not look for output-CAN logic in `can_adapter` — it is not there.

| Direction | Node (`app/atom/adapter/`) | Role |
|---|---|---|
| **Input** | `can_adapter`, `j3_adapter` | FreeTech `::adc23` RX structs → ADAS SPEC PODs, published on `GenerateTopic<T>()` topics |
| **Output** | `can_arbitrator` (`CanArbitrator`) | subscribes to every producer's node-suffixed topic, **resolves conflicts between functions contributing to the same frame**, writes the FreeTech TX structs |

`CanArbitrator` is the single central place for all output CAN. Its `Fill()` overloads
(`FT_DBC_VehicleDataTx`, `FT_DBC_Entertainment_TX_ADC23`, `FT_DBC_Chassis_TX_ADC23`) are lists of
per-function `Fill<FUNCTION>()` calls, so every signal's origin is visible at the call site.

**Its contract binds your node — get this wrong and the bug is on the bus, not in the arbitrator:**

- `CanArbitrator` does **no staleness handling**. It caches the last message per topic and never ages
  it out or substitutes a default; it cannot tell "node died" from "function went idle".
- Therefore **publish your output CAN cyclically**, not only on change, and **drive your signals back
  to their inactive/off values yourself** when you stop requesting something. A node that simply stops
  publishing leaves its last request on the bus indefinitely.
- Fields several functions contribute to are reset once per cycle and then merged, **never assigned** —
  strongest-warning-wins for `ADCU_LftlndSta`/`ADCU_RtlndSta`, bitwise OR for `ADCU_VibrationReq`,
  `ADCU_HazardLampReq`, `ADCU_DIMONOFFCommand`. So your node must publish its "off" value for them.

When your function produces output CAN, extend `CanArbitrator` with a cache, a subscription, and one
`Fill<YourFunction>()` overload per frame, and add contract tests next to the existing ones in
`adcu_soc_sw/tests/adapter/can_arbitrator_test.cpp`. (AHB and LDW already publish ADAS SPEC PODs on
suffixed topics; SEA, BLIS, RCTA and parking still publish a private per-function `CAN_output`
aggregate on a fixed topic — legacy shape, do not copy it.)

### Protocols — pick per topic
`ITC` (in-process, fastest — default for same-process signals), `ITC_ZMQ` (inter-thread/process),
`IPC_ZMQ` (same host), `TCP_ZMQ` (network, e.g. `.bag` record/replay), `MQTT` (vehicle/cloud).
Choosing is a one-token change; the same `Publish(msg)`/callback code works either way.

### MQTT is built in — never roll your own client
Do **not** instantiate a Paho client or a connection singleton. MQTT is just `Protocol::MQTT`; the
`AppContext` owns the broker connection (address from the Appware `.cfg`). Build the package with the
Appware `enable_mqtt` option on.

## Appware & ADAS SPEC API reference (authoritative — assume you don't have the sources)

When this skill runs you likely **won't** have the `appware` or `adas-spec` repos checked out. This
section is the exact public surface you need to write correct code; it is transcribed from the headers.
Everything is C++17. Don't guess signatures beyond this — if you need something not listed, ask the
user to show the header or build and read the compiler error.

### Appware — namespaces & headers
- `atom::aw::node::Node` — `<aw/node.h>`
- `atom::aw::context::AppContext` — `<aw/context.h>`
- `atom::aw::execution_manager::ExecutionManager` — `<aw/execution_manager.h>`
- `atom::aw::messaging::publisher::Publisher` — `<aw/messaging/publisher.h>`
- `atom::aw::messaging::protocols::Protocol` — `<aw/messaging/protocols.h>`
- `atom::aw::log::Logger` / `LogStream` / macros — `<aw/logger.h>`
- `atom::aw::core::Result<T, E>`, `MakeError`, `ErrorCode` — `<aw/core/result.h>`

### `atom::aw::node::Node` (the base class you inherit)
```cpp
// Constructor is PROTECTED — call it from your derived ctor:
explicit Node(context::AppContext& context, std::string name);   // `name` must be unique in process
Node(const Node&) = delete;                                       // non-copyable, non-movable

// Lifecycle hooks — override the ones you need (all run on the node's strand):
virtual void PreStart();    // before subs/timers start: load config, init logic
virtual void PostStart();   // after subs/timers start: first work, seed publishes
virtual void PreStop();     // before teardown (largely vestigial today)
virtual void PostStop();    // after teardown: cleanup only, NO async work

log::Logger& logger() noexcept;                       // per-node logger (see Logger below)
const std::string& Name() const;
time_manager::aw_clock::time_point Now() const;       // honors simulated time
bool IsActive() const;

// Create a publisher (usually in the ctor initializer list). Returns a shared_ptr.
std::shared_ptr<messaging::publisher::Publisher>
CreatePublisher(std::string_view topic, const messaging::protocols::Protocol& protocol);

// Create a subscription (usually in the ctor body). Two overloads:
template <class T>                                    // simple: payload only
std::shared_ptr<messaging::subscription::Subscription> CreateSubscription(
    std::string_view topic, const messaging::protocols::Protocol& protocol,
    std::function<void(const T&)> callback);
template <class T>                                    // detailed: payload + topic name + timestamp
std::shared_ptr<messaging::subscription::Subscription> CreateSubscription(
    std::string_view topic, const messaging::protocols::Protocol& protocol,
    messaging::Callback<T> callback);                 // void(const T&, const std::string&, ns)
// Exceptions thrown from a subscription callback are caught by the framework, counted in the
// Health Monitor, and rethrown — they will not silently corrupt the strand.

// Periodic timer (usually in the ctor). interval accepts any chrono duration ≤ microseconds res:
void ScheduleTimer(const std::chrono::microseconds& interval,
                   std::function<void()> callback,
                   std::string_view timer_name = "periodic_timer");

// One-shot async work on this node's strand (immediate or delayed):
void RunAsync(std::function<void()>&& callback);
template <typename Duration>
void RunAsync(std::function<void()>&& callback, Duration delay,
              std::string_view timer_name = "one_shot_timer");

// Persistence (call in PreStart; see Persistence user guide). Always provide a hardcoded default
// for every key you read — these guarantee durability, not initialization:
core::Result<core::SharedHandle<per::KeyValueStorage>, core::ErrorInfo> OpenKeyValueStorage(std::string_view ns);
core::Result<core::SharedHandle<per::FileStorage>,     core::ErrorInfo> OpenFileStorage(std::string_view ns);
```

### `Publisher` (`CreatePublisher` returns `std::shared_ptr<Publisher>`)
```cpp
template <typename T>                                 // publish any POD/serializable value
core::Result<void> Publish(T&& data,
    std::optional<std::chrono::nanoseconds> timestamp = std::nullopt,
    std::optional<std::chrono::nanoseconds> timeout   = std::nullopt) noexcept;
core::Result<void> Publish(const void* data, size_t size, /* timestamp, timeout */) noexcept;
std::optional<protocols::Protocol> GetProtocol() const;
std::optional<std::string_view>    GetTopic()    const;
```
Usage: publish the ADAS SPEC **POD** on every protocol — `CreateTypedPublisher<pod::T>(topic, protocol)`,
`pub->Publish(podValue);`. On ITC the object goes as is; on MQTT / TCP_ZMQ / IPC_ZMQ appware (≥ 2.7.0,
`base_impl_publisher.h`) serializes it itself via `ToProto().SerializeToString()` — the same proto bytes a
legacy node sent by hand, so byte parity with legacy and the bag recorder holds. Do **not** hand-serialize
proto into a `std::string` publisher for a new node (older migrated nodes — sea/tsr/blis debug proto — still
do; that is legacy, not the pattern). Exception: **ITC_ZMQ** with a trivially copyable POD sends the raw
struct bytes, not proto — keep debug/recorded topics off ITC_ZMQ. `Publish` is `noexcept` and returns a
`Result<void>` — check it on critical paths.

### `Protocol` enum
```cpp
enum class Protocol { ITC, ITC_ZMQ, IPC_ZMQ, TCP_ZMQ, MQTT };   // ToString(Protocol) available
```

### `Logger` (from `node.logger()`)
```cpp
LogStream LogFatal()/LogError()/LogWarn()/LogInfo()/LogDebug()/LogVerbose() const noexcept;
void SetLogLevel(LogLevel);  bool IsEnabled(LogLevel) const;     // LogLevel: kOff,kFatal,kError,kWarn,kInfo,kDebug,kVerbose
// Two equivalent call styles:
logger().LogInfo() << "started, n=" << count;                    // plain
LOG_INFO(logger())  << "started, n=" << count;                   // macro: also stamps __FUNCTION__/__LINE__
// (also LOG_DEBUG/LOG_WARN/LOG_ERROR/LOG_TRACE/LOG_CRITICAL)
```
**`LogStream` only accepts specific types**: `bool`, all fixed-width ints, `float`/`double`,
`std::string`, `std::string_view`, `const char*`, `const void*`, `std::thread::id`, and the
`LogHex8/16/32/64` / `LogBin*` wrappers. **It has no generic `operator<<`** — stream an **enum** as
`static_cast<int>(e)`, and format chrono/other types yourself. Max line is 1024 chars.

### `AppContext` (`<aw/context.h>`) — owns config, messaging, time, health
```cpp
explicit AppContext(std::string name,
    const std::optional<std::string>& config_path = std::nullopt,        // path to the .cfg
    const std::unordered_map<std::string, std::string>& env_variables = {},
    time_manager::Mode mode = time_manager::Mode::RealTime);             // or Mode::Simulated
AppContext(const AppContext&) = delete;  /* non-copyable AND non-movable — create once, pass by ref */

void InitializePublishersAndSubscribers();              // call ONCE after ctor, before nodes start
const config::Config& GetConfig() const;                // .cfg values, routing rules
health::HealthMonitor& GetHealthMonitor();              // per-node status snapshot
time_manager::aw_clock::time_point Now() const;  time_manager::Mode GetMode() const;
// Simulated-time control (Mode::Simulated; only while the ExecutionManager runs):
void SetInitialSimulatedTime(time_point);
core::Result<void> AdvanceSimulatedTime(time_point);
core::Result<void> AdvanceSimulatedTimeAndDrain(time_point);   // also runs the fired handlers
```

### `ExecutionManager` (`<aw/execution_manager.h>`) — owns the thread pool, runs nodes
```cpp
// Preferred construction (free function): default ~8 worker threads on a shared io_context.
auto mgr = atom::aw::execution_manager::BuildExecutionManager(context, {&n1, &n2, ...}); // shared_ptr
bool AddNode(node::Node* node);    bool AddNode(node::Node& node);     // only BEFORE Startup()
bool AddNodes(std::initializer_list<node::Node*>);                     // returns false if started
void Startup();    // spawns threads; per node: PreStart -> start subs&timers -> PostStart
void Shutdown();   // AsyncStop all nodes concurrently; ~5 s budget; keep PreStop/PostStop fast
```

### Error handling (`<aw/core/result.h>`)
New **synchronous** Appware APIs return `core::Result<T, E>` (default `E = core::ErrorCode`); build an
error with `core::MakeError(core::ErrorCode::FOO)`. The public API never names `tl::*`. **Async
callbacks do not use `Result`** — log via `logger()` and/or set degraded state instead. Wrap any
throwing third-party call (asio, zmqpp, Paho) in a thin try/catch that returns a `Result`.

### Appware `.cfg` essentials (passed to `AppContext`'s `config_path`)
Plain `key = value` file; controls the broker, ZMQ endpoints, routing, and log levels. Minimal file
for a laptop run against a local broker:
```ini
server_address_no_ssl = mqtt://127.0.0.1:1883     # MQTT broker URL (no SSL)
ssl_enable            = false
log_level             = INFO
```
Other keys you may meet: `server_address_ssl` (`mqtts://…`), `tcp_zmq_address_pub` /
`tcp_zmq_address_sub` (`tcp://host:port`, topic ignored — for `.bag` record/replay),
`log_level_<node_name>` (per-node level), `log_level_config_json` (path to JSON level config).
Config-driven routing (no code change) rewrites/bridges topics across protocols:
```ini
# {FROM_PROTO, "match-regex", TO_PROTO, "rewrite-with-$1"}
publisher_rules    = [{ITC_ZMQ, "(.*)", MQTT, "log/$1"}]
subscription_rules = [{ITC_ZMQ, "/adas/perception/(.*)", MQTT, "/appware/perception/$1"}]
renaming_rules     = [{"^(?!vehicle)(.*)": "vehicle/<VIN>/$1"}]   # <VIN> from env_variables
```
For pure-ITC laptop runs you need **no `.cfg` at all** — construct `AppContext("name")` and point the
node's MQTT topics at `Protocol::ITC` via its `AWNodeConfig`.

### ADAS SPEC — namespaces, headers, the two type families
- **Conan/CMake:** package `adas-spec/[>=x.y.z]@atom/{stable|local}`; `find_package(AdasSpec CONFIG REQUIRED)`;
  link `Atom::adas_spec` (umbrella) or components `Atom::messages` / `Atom::utils`.
- **POD type** `atom::<domain>::pod::<Msg>` — header `atom/messages/pod/<path>.pod.h`. Plain
  trivially-copyable struct; fields default-zero; CAN messages carry `timestamp` and `counter`; has
  `<Proto> ToProto() const`, `bool FromProto(const <Proto>&)`, and `operator==/!=`. **Use over ITC/ITC_ZMQ.**
- **Proto type** `atom::<domain>::<Msg>` — header `atom/messages/proto/<path>.pb.h`. A
  `google::protobuf::Message`: `SerializeToString`/`ParseFromString`, `set_x()/x()`, `descriptor()`.
  **Use serialized over MQTT/TCP_ZMQ.**
- **Domains seen in AHB** (illustrative paths/namespaces):
  `atom::can::bd` (body — `BCM03`, `CGW01`), `atom::can::ch` (chassis — `IBSStatus02/03`, `ACU01/02`),
  `atom::can::et` (entertainment/output — `Switches01`, `ADCUBodyReq`, `ADCU01`), `atom::can::pt`
  (powertrain), `horizon::j3` (vision — `VisionLightList`, `VisionImageFail`), `adas::dtc` (`DTCReport`),
  and `vehicle/atom/vehicle_api` (the `VehicleAssist…` proto messages + `TypesEnums…_Values` enums).
- **`adas_spec::utils::GenerateTopic<T>()`** — header `adas_spec/utils/topic.h`:
  ```cpp
  template <typename T> std::string GenerateTopic();   // runtime (NOT constexpr); needs the proto descriptor
  // Topic = "/<proto-file-path-without-.proto>/<MessageName>". Accepts the proto OR the pod type:
  //   GenerateTopic<atom::can::bd::BCM03>()      -> "/vehicle/atom/can/bd/BCM03"
  //   GenerateTopic<atom::can::bd::pod::BCM03>() -> "/vehicle/atom/can/bd/BCM03"  (same string)
  // Output CAN only: append the producing node's name so CanArbitrator can tell producers apart:
  //   GenerateTopic<atom::can::et::ADCUBodyReq>() + "AHB" -> "/vehicle/atom/can/et/ADCUBodyReqAHB"
  ```
  Idiom: topic from the **proto/descriptor** type, payload as the **`::pod::`** type.
- **POD↔string bridge** (header `atom/messages/pod/pod_traits.h`): free helpers
  `SerializeToString(pod)` / `ParseFromString(pod, data)` convert a POD via its proto — handy if you
  ever need to send a POD over MQTT/TCP.
- **If a signal has no ADAS SPEC type, add it to ADAS SPEC** (define the `.proto`, regenerate) — never
  invent a local struct in the function.

## The migration recipe (do it all at once)

State this plan back to the user, then execute it, **building and testing as you go**.

**Step 0 — move the function into its own repository.** If the implementation in `adcu_soc_sw` is
complete, lift it into a standalone Git repo. Don't hand-build scaffolding — **copy and adapt** the
project layout, `conanfile.py`, `CMakeLists.txt`, and `.gitlab-ci.yml` from the `ahb` repo (templates
below). Use **floating version ranges** in `requirements()` and **do not commit a `conan.lock`**.
Give the new repo the one-command dev environment — checked-in `dev` CMake presets, a `justfile`,
and the root `compile_commands.json` symlink — by following the **`cpp-dev-env` skill**.
→ *verify (build it):* `conan atom:install -t release && conan build conan -s build_type=Release` —
the empty package configures and links.

**Step 1 — inventory the signals.** Classify each input/output: in-process → ADAS SPEC **POD** over
**ITC**; vehicle/cloud → ADAS SPEC **proto** over **MQTT**. If a type is missing from ADAS SPEC, add
it *there* first — never invent a local mirror struct.
→ *verify:* every signal has a real ADAS SPEC type and a chosen protocol.

**Step 2 — write the Appware node** (template below). All pub/sub/timers in the constructor; ADAS SPEC
types in/out; built-in `logger()`; built-in MQTT; **no synchronization primitives**; config/init in
`PreStart()`.
→ *verify (compile it):* builds against `atom::appware` + `Atom::adas_spec` with **no BSW headers**.

**Step 3 — delete what the framework now owns.** Remove every owned `std::thread`, `std::atomic` stop
flag, `sleep` loop; every mutex on node-local state; every manual ZMQ/MQTT client and hand-rolled
serialization; every local mirror struct of a CAN/sensor message.
→ *verify:* `grep -nE 'std::thread|mutex|atomic|condition_variable|zmq|MqttClient|MQTTNodeSingleton'`
(adcu `MQTTNodeSingleton` is not a hand-rolled client — a legacy wrapper over `AppContext::AccessibleMqttSubscribe`,
i.e. AW messaging, so `.cfg` subscription/renaming rules already apply to it; in the AW node use `CreateSubscription`
with `Protocol::MQTT` directly.)
returns nothing in the function.

**Step 4 — write unit tests and run them.** Keep the decision logic in a plain class so it tests with
no broker and no real time (drive it with ADAS SPEC PODs + a mock clock, assert on outputs). Add
node-level tests over topics with simulated time where useful. Register with `gtest_discover_tests`.
→ *verify (run them):* `conan build conan -s build_type=Release -o build_testing=True
-c tools.build:skip_test=False` is green; ask the user to run it if you can't.

**Step 5 — wire the consumer.** Make `adcu_soc_sw` (or the embedding app) consume the package:
`self.requires("<name>/[>=…]@atom/stable")`, `find_package(<name> CONFIG REQUIRED)` + link
`atom::<name>`, switch includes to `<atom/<name>/node.h>`, delete the old in-tree sources/submodule,
and construct the node with its `AWNodeConfig`, adding it to the existing `ExecutionManager`.
→ *verify:* the consumer builds with the function's sources removed (ask the user to build `adcu_soc_sw`).

**Step 6 — CI/CD that builds, tests, and publishes to Nexus.** Adapt the `.gitlab-ci.yml` template
below: set `PROJECT_NAME`, keep the channel rules (**tag → `@atom/stable`, MR → `@atom/mr-<IID>`**).
→ *verify:* a tag pipeline goes green through `publish` and the package appears on Nexus.

---

## Reference templates (copy and adapt; rename `myfeature`)

These are generalized from the `ahb` repo. Keep them faithful — they encode project conventions
(git-derived version, floating ranges, `transitive_headers`/`PUBLIC` linkage, the shared CI templates).

### Project structure

```text
myfeature/
├── CMakeLists.txt
├── README.md
├── .gitlab-ci.yml
├── .gitignore                       # must ignore: build/, CMakeUserPresets.json, compile_commands.json, .cache/
├── CMakePresets.json                # dev/dev-debug presets (see the cpp-dev-env skill)
├── justfile                         # one-command dev workflow (see the cpp-dev-env skill)
├── conan/
│   └── conanfile.py
├── config/
│   └── myfeature_config.json        # optional runtime config the node loads
├── include/atom/myfeature/
│   ├── node.h                       # the Appware node (public API)
│   ├── parameters.h                 # config struct + reader (optional)
│   └── state_machine.h              # your decision logic (kept ~unchanged)
├── src/
│   ├── node.cpp
│   ├── parameters.cpp
│   └── state_machine.cpp
└── tests/
    ├── CMakeLists.txt
    ├── main.cpp                     # gtest entry point
    ├── myfeature_unittest.cpp
    └── mock_clock.hpp               # drive logic with simulated time
```

### `conan/conanfile.py`

```python
import os
from conan import ConanFile
from conan.tools.cmake import CMake, cmake_layout, CMakeToolchain, CMakeDeps
from conan.tools.files import copy, collect_libs
from conan.tools.scm import Git
from conan.errors import ConanException

required_conan_version = ">=2.0"


class MyFeature(ConanFile):
    name = "myfeature"
    package_type = "library"
    url = "https://gitlab.int.e-kama.com/adas/software/feature_implementation/myfeature"
    description = "ADAS <My Feature> library"
    topics = ("adas", "feature")

    settings = "os", "compiler", "build_type", "arch"
    revision_mode = "hash"
    languages = "C++"
    options = {
        "shared": [True, False],
        "fPIC": [True, False],
        "build_testing": [True, False],
        "use_asan": [True, False],
    }
    default_options = {
        "shared": False,
        "fPIC": False,
        "build_testing": True,
        "use_asan": False,
    }

    def set_version(self):
        # Version from git: tagged "v1.0.0" -> "1.0.0"; otherwise "<tag>-<N>-g<hash>".
        try:
            git = Git(self, self.recipe_folder)
            version = git.run("describe --tags")
            self.version = version[1:] if version.startswith("v") else version
        except ConanException:
            self.version = "0.0.0"

    def export_sources(self):
        src = os.path.join(self.recipe_folder, "..")
        for pattern in ("CMakeLists.txt", "include/*", "src/*", "config/*", "tests/*"):
            copy(self, pattern, src, self.export_sources_folder)

    def requirements(self):
        # Floating ranges so Conan resolves one consistent graph downstream. NO conan.lock.
        self.requires("adas-spec/[>=1.6.1]@atom/stable", transitive_headers=True)
        self.requires(
            "appware/[>=2.3.3]@atom/stable",
            options={"enable_mqtt": True},           # drop if the function has no MQTT signals
            transitive_headers=True,
        )
        self.requires("boost/[>=1.83.0]", transitive_headers=True)          # if you use Boost
        self.requires("nlohmann_json/[>=3.11.0]", transitive_headers=True)  # if you parse JSON config
        self.test_requires("gtest/[>=1.14.0]")

    def build_requirements(self):
        self.tool_requires("cmake/[>=3.29]")

    def layout(self):
        self.folders.root = ".."
        cmake_layout(self)
        self.cpp.source.includedirs = [os.path.join("..", "include")]

    def generate(self):
        tc = CMakeToolchain(self)
        tc.cache_variables["BUILD_TESTING"] = self.options.build_testing
        tc.cache_variables["USE_ASAN"] = self.options.use_asan
        tc.cache_variables["BUILD_SHARED_LIBS"] = self.options.shared
        tc.generate()
        CMakeDeps(self).generate()

    def build(self):
        cmake = CMake(self)
        cmake.configure()
        cmake.build()
        if self.options.build_testing and not self.conf.get("tools.build:skip_test", default=True):
            cmake.test()

    def package(self):
        CMake(self).install()

    def package_info(self):
        self.cpp_info.includedirs = ["include"]
        self.cpp_info.libdirs = ["lib"]
        self.cpp_info.libs = collect_libs(self)
        self.cpp_info.set_property("cmake_file_name", "myfeature")
        self.cpp_info.set_property("cmake_target_name", "atom::myfeature")
```

### `CMakeLists.txt`

```cmake
cmake_minimum_required(VERSION 3.29)
project(myfeature VERSION 1.0 LANGUAGES CXX)

include(CTest)

option(USE_ASAN "Build with AddressSanitizer" OFF)

find_package(AdasSpec       CONFIG REQUIRED)
find_package(appware        CONFIG REQUIRED)
find_package(Boost          CONFIG REQUIRED)   # drop if unused
find_package(nlohmann_json  CONFIG REQUIRED)   # drop if unused

add_library(myfeature)
add_library(atom::myfeature ALIAS myfeature)
target_sources(myfeature PRIVATE
        src/node.cpp
        src/parameters.cpp
        src/state_machine.cpp)

# PUBLIC: public headers transitively expose these deps' symbols (matches
# transitive_headers=True), so consumers link only atom::myfeature.
target_link_libraries(myfeature PUBLIC
        Atom::adas_spec
        atom::appware
        Boost::boost
        nlohmann_json::nlohmann_json)

target_include_directories(myfeature PUBLIC
        $<BUILD_INTERFACE:${PROJECT_SOURCE_DIR}/include>
        $<INSTALL_INTERFACE:include>)

if (USE_ASAN)
    target_compile_options(myfeature PUBLIC -fsanitize=address -fno-omit-frame-pointer)
    target_link_options(myfeature PUBLIC -fsanitize=address)
endif ()

include(GNUInstallDirs)
install(TARGETS myfeature EXPORT myfeatureTargets
        ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR}
        LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR}
        RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
install(DIRECTORY ${PROJECT_SOURCE_DIR}/include/ DESTINATION include)
install(DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/config/ DESTINATION share/atom/${PROJECT_NAME})

if (BUILD_TESTING)
    find_package(GTest CONFIG REQUIRED)
    add_subdirectory(tests)
endif ()
```

### `tests/CMakeLists.txt`

```cmake
set(EXE_NAME "myfeature_test_exe")

add_executable(${EXE_NAME} main.cpp myfeature_unittest.cpp)

# so main.cpp / the unittest can find "mock_clock.hpp" etc.
target_include_directories(${EXE_NAME} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})

# atom::myfeature exports its deps PUBLICly, so only the lib + GTest are needed.
target_link_libraries(${EXE_NAME} PRIVATE atom::myfeature GTest::gtest)

include(GoogleTest)
gtest_discover_tests(${EXE_NAME} TEST_PREFIX "myfeature::")
```

### `.gitlab-ci.yml`

```yaml
---
include:
  - project: 'adas/devops/gitlab-remote-includes'
    ref: "master"
    file:
      - "/templates/code-style.yml"
      - '/templates/conan-package-ci.yml'

variables:
  TZ: "Europe/Moscow"
  LANG: "en_US.UTF-8"
  CONAN_HOME: "/home/conan2/.conan2"
  CONAN_USER: "atom"
  PROJECT_NAME: "myfeature"      # <- rename to your package

default:
  tags:
    - adas-infra-common

# A pipeline (and Conan upload) fires in exactly two cases:
#   * tag pipeline        -> myfeature/<version>@atom/stable
#   * merge request event -> myfeature/<version>@atom/mr-<IID>
# Post-merge commits on the default branch do NOT start a pipeline.
workflow:
  rules:
    - if: '$CI_COMMIT_TAG'
      variables: { CONAN_CHANNEL: "stable" }
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
      variables: { CONAN_CHANNEL: "mr-$CI_MERGE_REQUEST_IID" }

stages: [lint, build, test, publish]

code-style:
  stage: lint
  extends: ".code_style_check"
  retry: 0
  rules:
    - if: $CI_MERGE_REQUEST_TARGET_BRANCH_NAME == $CI_DEFAULT_BRANCH
    - if: $CI_PIPELINE_SOURCE == "push"
  allow_failure: true

build:
  extends: [.cpp:build]
  stage: build
  variables:
    CONAN_OPTIONS: >
      -o build_testing=False
  script:
    - conan atom:install -t release
    - conan build conan -of build -s build_type=Release $CONAN_OPTIONS

test:
  extends: [.cpp:test]
  stage: test
  variables:
    CONAN_OPTIONS: >
      -o build_testing=True
  script:
    - conan atom:install -t release
    - conan build conan -of build -s build_type=Release -c tools.build:skip_test=False $CONAN_OPTIONS

cpp_publish:
  extends: [.cpp:publish]
  stage: publish
```

The shared `conan-package-ci.yml` provides the `.cpp:build` / `.cpp:test` / `.cpp:publish` jobs; the
`publish` stage uploads to the Atom Conan remote on **Nexus** (`@atom/stable` on a tag, `@atom/mr-<IID>`
on an MR). You mostly set `PROJECT_NAME` and keep the `workflow` rules.

### Node header — `include/atom/myfeature/node.h`

```cpp
#pragma once

#include <aw/context.h>
#include <aw/messaging/protocols.h>
#include <aw/node.h>
#include <adas_spec/utils/topic.h>

#include <atom/messages/pod/vehicle/atom/can/bd.pod.h>     // the ADAS SPEC types you consume/produce
#include <atom/messages/pod/vehicle/atom/can/et.pod.h>
#include <atom/messages/proto/vehicle/atom/vehicle_api.pb.h>

#include <memory>
#include <string>

namespace atom::myfeature
{
// Topics and protocols are DATA, not hard-coded literals — lets you point IVI at ITC for laptop runs.
struct AWNodeConfig
{
    std::string command_topic{"/assist/myFeatureCommand"};   // MQTT in  (typed POD subscription: appware FromProto)
    std::string status_topic {"/assist/myFeatureStatus"};    // MQTT out (typed POD publisher: appware ToProto)
    atom::aw::messaging::protocols::Protocol command_protocol{
        atom::aw::messaging::protocols::Protocol::MQTT};
    std::string config_path{"/opt/adas_main_app/myfeature/myfeature_config.json"};
};

class MyFeatureNode final : public atom::aw::node::Node
{
public:
    explicit MyFeatureNode(atom::aw::context::AppContext& ctx, const AWNodeConfig& cfg = {});
    ~MyFeatureNode() override = default;

    void PreStart() override;       // load config, init logic — messaging wired but not yet flowing

private:
    using PublisherPtr = std::shared_ptr<atom::aw::messaging::publisher::Publisher>;

    void OnTimer();                                          // periodic heartbeat
    void Handle(const atom::can::bd::pod::BCM03& data);      // one overload per POD input
    void Handle_Command(const std::string& bytes);          // legacy style; prefer Handle(const pod::Command&)

    AWNodeConfig cfg_;
    PublisherPtr status_pub_;
    PublisherPtr can_out_pub_;
    // plain members for node-local state — NEVER a mutex/atomic/thread:
    std::size_t loop_counter_{0};
};
}  // namespace atom::myfeature
```

### Node source — `src/node.cpp`

```cpp
#include "atom/myfeature/node.h"

namespace atom::myfeature
{
using aw_protocol = atom::aw::messaging::protocols::Protocol;
using adas_spec::utils::GenerateTopic;

MyFeatureNode::MyFeatureNode(atom::aw::context::AppContext& ctx, const AWNodeConfig& cfg)
    : atom::aw::node::Node(ctx, "MyFeature")                 // unique node name
    , cfg_(cfg)
    // Outputs: CAN POD over ITC (in-process); status proto over MQTT.
    // Output CAN topics get the node name as suffix — several nodes can produce the
    // same frame, and CanArbitrator (adcu_soc_sw) tells them apart by topic:
    , status_pub_ (CreatePublisher(cfg_.status_topic, cfg_.command_protocol))
    , can_out_pub_(CreatePublisher(GenerateTopic<atom::can::et::ADCU01>() + "MyFeature", aw_protocol::ITC))
{
    using namespace std::chrono_literals;

    // 1) periodic work — strand-driven, replaces any owned thread + sleep loop.
    ScheduleTimer(20ms, [this] { OnTimer(); });

    // 2) inputs: POD payload over ITC; topic from the descriptor type.
    CreateSubscription<atom::can::bd::pod::BCM03>(
        GenerateTopic<atom::can::bd::BCM03>(), aw_protocol::ITC,
        [this](const atom::can::bd::pod::BCM03& d) { Handle(d); });

    // 3) MQTT input: protobuf carried as std::string, parsed in the handler.
    CreateSubscription<std::string>(
        cfg_.command_topic, cfg_.command_protocol,
        [this](const std::string& bytes) { Handle_Command(bytes); });
}

void MyFeatureNode::PreStart()
{
    logger().LogInfo() << "MyFeature starting; config=" << cfg_.config_path;
    // load config / initialize your state machine here (this->state_machine_.initiate(), etc.)
}

void MyFeatureNode::OnTimer()
{
    // Runs on the node's strand — touch members freely, no locks.
    atom::can::et::pod::ADCU01 out{};
    // … fill `out` from internal state …
    can_out_pub_->Publish(out);                              // POD publish over ITC

    // Publish status as protobuf over MQTT: serialize a proto to a string, publish the string.
    VehicleAssistAdaptiveHighBeamState status;               // example proto type
    // … status.set_…(…) …
    std::string bytes;
    status.SerializeToString(&bytes);
    status_pub_->Publish(std::move(bytes));

    ++loop_counter_;
}

void MyFeatureNode::Handle(const atom::can::bd::pod::BCM03& data)
{
    logger().LogDebug() << "BCM03 in: MainBeamReq=" << static_cast<int>(data.BCM_MainBeamReq);
    // update node-local state — no synchronization needed
}

void MyFeatureNode::Handle_Command(const std::string& bytes)
{
    VehicleAssistAdaptiveHighBeamCommand cmd;                // example proto type
    cmd.ParseFromString(bytes);
    // … feed cmd into your logic …
}
}  // namespace atom::myfeature
```

### Local simulator — `sim_main.cpp` (run the node on a laptop, no broker)

```cpp
#include <aw/context.h>
#include <aw/execution_manager.h>
#include <aw/messaging/protocols.h>
#include <aw/node.h>
#include <adas_spec/utils/topic.h>
#include <atom/messages/pod/vehicle/atom/can/bd.pod.h>
#include <atom/messages/pod/vehicle/atom/can/et.pod.h>
#include <atom/myfeature/node.h>

#include <chrono>
#include <thread>

using aw_protocol = atom::aw::messaging::protocols::Protocol;
using adas_spec::utils::GenerateTopic;

// Feeds the inputs the function expects.
class StimulusNode final : public atom::aw::node::Node
{
public:
    explicit StimulusNode(atom::aw::context::AppContext& ctx)
        : Node(ctx, "stimulus")
        , bcm_pub_(CreatePublisher(GenerateTopic<atom::can::bd::BCM03>(), aw_protocol::ITC))
    {
        ScheduleTimer(std::chrono::milliseconds(50), [this] {
            atom::can::bd::pod::BCM03 msg{};
            // … set fields to drive a scenario …
            bcm_pub_->Publish(msg);
        });
    }
private:
    std::shared_ptr<atom::aw::messaging::publisher::Publisher> bcm_pub_;
};

// Observes what the function produces.
class MonitorNode final : public atom::aw::node::Node
{
public:
    explicit MonitorNode(atom::aw::context::AppContext& ctx) : Node(ctx, "monitor")
    {
        // Output CAN is published on the node-suffixed topic — subscribe to that:
        CreateSubscription<atom::can::et::pod::ADCU01>(
            GenerateTopic<atom::can::et::ADCU01>() + "MyFeature", aw_protocol::ITC,
            [this](const atom::can::et::pod::ADCU01& m) {
                logger().LogInfo() << "out: HighBeamReq=" << static_cast<int>(m.ADCU_AHB_HighBeam_Req);
            });
    }
};

int main()
{
    atom::aw::context::AppContext context("myfeature_sim");   // RealTime; no .cfg needed for pure ITC
    context.InitializePublishersAndSubscribers();             // once, before nodes start

    atom::myfeature::AWNodeConfig cfg{};
    cfg.command_protocol = aw_protocol::ITC;                  // override MQTT -> ITC, no broker needed

    atom::myfeature::MyFeatureNode node(context, cfg);
    StimulusNode stimulus(context);
    MonitorNode  monitor(context);

    auto mgr = atom::aw::execution_manager::BuildExecutionManager(
        context, {&node, &stimulus, &monitor});
    mgr->Startup();
    std::this_thread::sleep_for(std::chrono::seconds(3));
    mgr->Shutdown();
}
```

To exercise the real MQTT path instead, run a local `mosquitto`, point the Appware `.cfg` at it
(`server_address_no_ssl = mqtt://127.0.0.1:1883`), construct the context with that cfg path, and leave
`command_protocol = MQTT`. Ask the user to start the broker if you can't.

### Consumer integration (in `adcu_soc_sw`)

```cpp
// conanfile.py:  self.requires("myfeature/[>=1.0.0]@atom/stable", options={"build_testing": False})
// CMake:         find_package(myfeature CONFIG REQUIRED); target_link_libraries(... atom::myfeature)
#include <atom/myfeature/node.h>

atom::myfeature::AWNodeConfig cfg{};
node_ = std::make_unique<atom::myfeature::MyFeatureNode>(aw_context, cfg);
exec_manager_.AddNode(node_.get());     // BEFORE exec_manager_.Startup()
```
On the **input** side, the generic `can_adapter`/`j3_adapter` boundary nodes already publish the ADAS
SPEC POD topics your node subscribes to. On the **output** side, `CanArbitrator`
(`app/atom/adapter/can_arbitrator.{h,cpp}`) subscribes to each producer's node-suffixed topic
(`GenerateTopic<Msg>() + "<NodeName>"`) and merges the frames into the BSW TX structs — that is the
only place output CAN conflicts are resolved. You add your node, and — if it produces output CAN —
its cache, subscription and `Fill<YourFunction>()` overload in `CanArbitrator`, publishing cyclically
per the contract above.

---

## Anti-patterns to remove on sight (transitional scaffolding)

- **A per-function adapter** that converts BSW structs field-by-field into bespoke topic structs. The
  finished function subscribes to ADAS SPEC POD topics directly; the only translation left is
  *generic*, shared boundary infrastructure in `adcu_soc_sw` (not the package), split by direction —
  `can_adapter`/`j3_adapter` inbound, `CanArbitrator` outbound.
- **Hand-written mirror structs** for CAN/sensor messages (sometimes under a misleading `_generated/`
  dir) carrying their own topic strings → replace with ADAS SPEC PODs + `GenerateTopic<>()`.
- **A kept MQTT singleton** or any direct Paho/ZMQ client → `Protocol::MQTT` / `Protocol::*_ZMQ`.
- **Owned threads, atomics, mutexes, `sleep` loops** → strand + `ScheduleTimer`/`RunAsync`.
- **`conan.lock` committed** to the function repo, or **pinned exact dep versions** → floating ranges.

## Definition of done — checklist

- [ ] Function lives in its own repo, structured like `ahb`, and **builds standalone via Conan**.
- [ ] Node inherits `atom::aw::node::Node`; all pub/sub/timers in the constructor; config/init in `PreStart`.
- [ ] No `std::thread`/mutex/atomic/condition_variable anywhere in the function.
- [ ] All signals use ADAS SPEC types + `GenerateTopic<>()`; typed POD publishers on every protocol (appware serializes to proto off ITC; not ITC_ZMQ for recorded topics).
- [ ] Output CAN published to `GenerateTopic<Msg>() + "<NodeName>"`, **cyclically**, including the inactive/off state; `CanArbitrator` (not `can_adapter`) gains the cache, subscription, `Fill<YourFunction>()` overload and contract tests. Input CAN topics unsuffixed.
- [ ] MQTT uses the built-in client (`Protocol::MQTT`, `enable_mqtt` option); no hand-rolled client.
- [ ] Old→new signal mapping re-derived and **covered by tests that pass**.
- [ ] `conanfile.py` uses floating ranges, `transitive_headers=True`, git `set_version()`; **no `conan.lock`**.
- [ ] `CMakeLists.txt` exports `atom::<name>`, links deps `PUBLIC`, installs headers/config.
- [ ] Tests **built and run green** under Conan (`build_testing=True` + `tools.build:skip_test=False`).
- [ ] `.gitlab-ci.yml` builds, tests, and publishes to Nexus (tag → stable, MR → mr-<IID>).
- [ ] Consumer (`adcu_soc_sw`) updated to the package and **builds**; old in-tree sources/submodule deleted.
- [ ] The node has been **run** (local simulator or in `adcu_soc_sw`) and observed to behave.

For the full narrative, before/after diffs, and the AHB three-stage history, see
`appware/docs/migration/Appware Migration User Guide.md`.
