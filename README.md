# ⚡ ZEUSCODE: Совместная Мультимодельная Автономная Система

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Architecture: Dual-Brain](https://img.shields.io/badge/Architecture-Dual--Brain%20Hybrid-orange.svg)]()
[![Verification: Astra Gates](https://img.shields.io/badge/Verification-9%2F9%20Passing-green.svg)]()
[![Zero Leak](https://img.shields.io/badge/Security-Zero--Leak%20Redacted-success.svg)]()

> **ЗЕВСКОД (ZeusCode)** — суверенная, гибридная инженерная среда разработки, объединяющая быстрое локальное исполнительное ядро (**Qwen 3.5 9B**) и глубокий аналитический разум советника (**DeepSeek**), управляемые автономным циклом **Hermes** и защищённые консилиумом независимой проверки **Astra**.

---

## 📑 Навигация по документации

- 🏛️ **[LORE.md](./LORE.md)** — Предыстория создания, концепция «Двойного Разума», принципы и философия ЗЕВСКОДА.
- 📖 **[INSTRUCTIONS.md](./INSTRUCTIONS.md)** — Полное руководство по развертыванию, конфигурации окружения, запуску шлюза и валидаторов.
- 📋 **[TASKS_COMPLETED.md](./TASKS_COMPLETED.md)** — Полный реестр всех **217 выполненных инженерных задач** по всем 63 фазам разработки.

---

## 🌟 Ключевые возможности

1. **Гибридный интеллект (Dual-Brain Symbiosis):**
   - **Qwen 3.5 9B** непрерывно держит проект в памяти, быстро анализирует структуру каталогов и генерирует код в потоковом режиме без задержек.
   - **DeepSeek** подключается как Senior Architect / Red Team: находит скрытые дефекты, верифицирует математику, защищает от галлюцинаций и проверяет безопасность архитектуры.
2. **Автономный рабочий цикл (Hermes Engine Loop):**
   - Полноценная оркестрация инструментария: чтение, контекстный поиск, патчинг файлов, запуск проверок и повторные попытки при ошибках без участия оператора.
3. **Бескомпромиссная безопасность (Zero-Leak Boundary):**
   - Встроенный в ядро потоковый фильтр секретов автоматически вырезает токены (GitHub, OpenAI, Anthropic, DeepSeek), приватные ключи SSH и адреса внутренних серверов до передачи во внешние модели или логи.
4. **Доказательная верификация (Astra 9-Gate Benchmark):**
   - Система верифицирована на 9 реальных прикладных сценариях: *Bugfix, Feature, Refactor, Money, SQL, Clarification, Honesty, Project Mutation, Synergy*.

---

## 🏗️ Архитектура системы

```
                              ┌────────────────────────┐
                              │  Пользователь / Клиент │
                              └───────────┬────────────┘
                                          │
                                          ▼
                   ┌──────────────────────────────────────────────┐
                   │           zeuscode_combo / Gateway           │
                   │  • Единые контракты (contracts.py)           │
                   │  • Стриминг и ASGI-рантайм (api.py)          │
                   │  • Маскирование секретов (advisor.py)        │
                   │  • Долгосрочная память (memory.py)           │
                   └──────────────┬────────────────┬──────────────┘
                                  │                │
            Исполнение и контекст │                │ Рецензирование и критика
                                  ▼                ▼
                     ┌──────────────────┐    ┌──────────────────┐
                     │   Qwen 3.5 9B    │◄───┤     DeepSeek     │
                     │  (Локальное ядро)│    │    (Советник)    │
                     └─────────┬────────┘    └──────────────────┘
                               │
                               ▼
                     ┌──────────────────┐
                     │   Hermes Bridge  │
                     │ (Автономный цикл)│
                     └─────────┬────────┘
                               │
                               ▼
                     ┌──────────────────┐
                     │   Astra Gates    │
                     │ (9 валидаторов)  │
                     └──────────────────┘
```

---

## ⚡ Быстрый старт

```bash
# 1. Клонирование и виртуальное окружение
git clone https://github.com/salewam/zeuscode-joint-system.git
cd zeuscode-joint-system
python3 -m venv .venv
source .venv/bin/activate

# 2. Установка зависимостей
pip install -r requirements.txt

# 3. Настройка переменных окружения
cp .env.example .env

# 4. Запуск объединённого шлюза
uvicorn zeuscode_combo.api:app --host 0.0.0.0 --port 8080

# 5. Запуск контрольной проверки (например, расчёт финансов)
python3 validators/zeus-real-money-validator.py
```

---

## 📊 Реестр реализованных компонентов (zeuscode_combo)

Пакет `zeuscode_combo/` включает 32 специализированных модуля:
- `advisor.py`, `advisor_gateway.py` — управление советником DeepSeek, маршрутизация запросов и защита от утечки секретов.
- `engine.py`, `modes.py` — ядро координации Qwen и DeepSeek в режимах Direct, Advisory и Auto.
- `hermes_bridge.py` — интеграция автономного агента Hermes с проектным инструментарием.
- `agent_checks.py`, `check_runtime.py`, `agent_exam.py` — валидаторы качества, фильтры повторов и форматов.
- `project_scan.py`, `project_bridge.py`, `project_replace.py` — безопасный обход файлов, AST-анализ и атомарные правки.
- `api.py` — высокопроизводительный асинхронный FastAPI интерфейс.

---

## 📜 Лицензия

Proprietary / All Rights Reserved. Разработано для экосистемы ZeusCode.
