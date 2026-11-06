# Многопоточность в C++17

В C++17 НЕТ: jthread, coroutines, latch/barrier, semaphore (это C++20).
Есть: thread, mutex, shared_mutex, condition_variable, atomic, async/future.

## Поток + обязательный join
```cpp
std::thread t([]{ work(); });
t.join();                       // без join/detach деструктор вызовет terminate!
```
RAII-джойнер, чтобы не забывать:
```cpp
struct Joiner {
    std::thread t;
    ~Joiner() { if (t.joinable()) t.join(); }
};
```

## Мьютексы
```cpp
std::mutex m_;
{
    std::lock_guard lock(m_);           // простой случай (CTAD, без <>)
    shared_state_++;
}
std::scoped_lock lock(m1_, m2_);        // несколько мьютексов без дедлока
std::shared_mutex rw_;
std::shared_lock rl(rw_);               // много читателей
std::unique_lock wl(rw_);               // один писатель
```
Держи критическую секцию минимальной; никогда не зови чужой код под локом.

## condition_variable — ждать событие
```cpp
std::mutex m_; std::condition_variable cv_; bool ready_ = false;
// потребитель
std::unique_lock lk(m_);
cv_.wait(lk, [&]{ return ready_; });    // ВСЕГДА с предикатом (spurious wakeups)
// производитель
{ std::lock_guard lk(m_); ready_ = true; }
cv_.notify_one();
```

## Атомики — только для простых флагов/счётчиков
```cpp
std::atomic<bool> stop_{false};
std::atomic<int> counter_{0};
counter_.fetch_add(1, std::memory_order_relaxed);   // счётчик без синхронизации данных
```
Дефолтный seq_cst корректен всегда; relaxed/acquire/release — только если понимаешь зачем.
Структуры данных на атомиках (lock-free) — не писать самому, брать mutex.

## async / future — разовая фоновая задача с результатом
```cpp
auto fut = std::async(std::launch::async, compute, arg);   // ЯВНО указывай launch::async
int r = fut.get();                                          // проброс исключений — тоже тут
```

## Правила
- Данные под одним мьютексом с их инвариантом; мьютекс — член класса рядом с данными.
- Не смешивай atomic и mutex для одних данных.
- Передавай данные между потоками по значению/move, а не ссылками на стек.
- Гонки ловит ThreadSanitizer: `-fsanitize=thread` (отдельная сборка, несовместим с ASan).
