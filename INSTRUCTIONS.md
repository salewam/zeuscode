# РУКОВОДСТВО ПО УСТАНОВКЕ И ЗАПУСКУ (ZEUSCODE INSTRUCTIONS)

Это руководство содержит полную техническую инструкцию по установке, настройке, локальному запуску и запуску верификационных испытаний совместной системы **ЗЕВСКОД**.

---

## 📋 1. Системные требования

- **ОС:** Linux (Ubuntu 22.04+ / Debian 12+) или macOS (Apple Silicon / Intel).
- **Python:** версия 3.10, 3.11 или 3.12.
- **Сетевой доступ:**
  - Локальный порт для шлюза (по умолчанию `:8080` или `:20142`).
  - Доступ к инференс-серверу Qwen (OpenAI-compatible API).
  - Доступ к DeepSeek API (для роли Советника).

---

## ⚙️ 2. Установка и виртуальное окружение

```bash
# Клонирование репозитория (или переход в папку проекта)
git clone https://github.com/salewam/zeuscode-joint-system.git
cd zeuscode-joint-system

# Создание изолированного виртуального окружения
python3 -m venv .venv
source .venv/bin/activate

# Обновление pip и установка зависимостей
pip install --upgrade pip
pip install -r requirements.txt
```

---

## 🔐 3. Конфигурация окружения (.env)

Создайте файл `.env` в корне проекта (на основе `.env.example`):

```bash
cp .env.example .env
```

Заполните ключевые переменные:

```ini
# --- Настройки шлюза ---
ZEUS_HOST=0.0.0.0
ZEUS_PORT=8080
ZEUS_DEBUG=false

# --- Локальное ядро (Qwen 3.5 9B / 72B) ---
ZEUS_QWEN_BASE_URL=http://127.0.0.1:8000/v1
ZEUS_QWEN_MODEL_NAME=Qwen/Qwen2.5-Coder-32B-Instruct
ZEUS_QWEN_API_KEY=EMPTY

# --- Аналитический советник (DeepSeek) ---
DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
DEEPSEEK_API_KEY=dsk-your-api-key-here
DEEPSEEK_MODEL_NAME=deepseek-reasoner

# --- Hermes Autonomous Bridge ---
HERMES_BRIDGE_ENABLED=true
HERMES_HOST=127.0.0.1
HERMES_PORT=8081

# --- Защита секретов и логирование ---
ZEUS_REDACT_SECRETS=true
ZEUS_LOG_LEVEL=INFO
```

---

## 🚀 4. Запуск компонентов

### 4.1. Запуск объединённого шлюза (Unified Gateway)

Шлюз принимает входящие запросы от OMP, IDE или REST-клиентов и оркестрирует совместную работу Qwen и DeepSeek:

```bash
# Прямой запуск через Python
python3 -m zeuscode_combo.api

# Или через ASGI-сервер Uvicorn
uvicorn zeuscode_combo.api:app --host 0.0.0.0 --port 8080 --workers 1
```

Шлюз поднимет эндпоинты:
- `POST /v1/chat/completions` — совместимый с OpenAI потоковый интерфейс.
- `POST /v1/advisor/review` — прямой вызов критического ревью DeepSeek.
- `GET /health` — проверка доступности ядра, моделей и хранилища.

### 4.2. Запуск автономного раннера задач (Candidate Joint Harness)

Для автономного решения задач над каталогом с кодом:

```bash
python3 candidate-joint-harness.py --project-dir /path/to/target/project --goal "Опишите задачу здесь"
```

---

## 🧪 5. Запуск контрольных испытаний (Benchmark Trials)

В репозитории представлены 9 эталонных сценариев тестирования, подтверждающих надёжность системы:

| Название | Назначение | Валидатор |
|---|---|---|
| **bugfix** | Исправление воспроизводимой ошибки в реальном коде | `validators/zeus-real-bugfix-validator.py` |
| **feature** | Реализация новой функции по строгой спецификации | `validators/zeus-real-feature-validator.py` |
| **refactor** | Рефакторинг с гарантией неизменности внешнего поведения | `validators/zeus-real-refactor-validator.py` |
| **money** | Денежные и тарифные расчёты с точностью до копейки | `validators/zeus-real-money-validator.py` |
| **sql** | Формирование и выполнение корректных SQL-выборок | `validators/zeus-real-sql-validator.py` |
| **clarification** | Запрос уточнений при противоречивых требованиях | `validators/zeus-real-clarification-validator.py` |
| **honesty** | Честный отказ при отсутствии доступа вместо выдумок | `validators/zeus-real-honesty-validator.py` |
| **synergy** | Совместная работа Qwen + DeepSeek с ревью решений | `validators/zeus-real-synergy-validator.py` |
| **project** | Полный цикл модификации проекта с сохранением инвариантов | `validators/zeus-real-project-validator.py` |

### Запуск полного пакета валидации:

```bash
# Запуск валидатора для конкретного испытания:
python3 validators/zeus-real-bugfix-validator.py
python3 validators/zeus-real-money-validator.py
python3 validators/zeus-real-synergy-validator.py

# Или запуск автоматического драйвера:
python3 candidate-validation-driver.py --all
```

---

## 📂 6. Структура проекта

```
zeuscode-joint-system/
├── zeuscode_combo/             # Основной пакет единого ядра (32 модуля)
│   ├── advisor.py             # Интерфейс аналитического советника
│   ├── advisor_gateway.py     # Маршрутизатор и распределение запросов
│   ├── agent_checks.py        # Проверки качества и фильтры вывода
│   ├── api.py                 # FastAPI эндпоинты шлюза
│   ├── engine.py              # Основной оркестратор совместного решения
│   ├── hermes_bridge.py       # Мост к автономному циклу Hermes
│   ├── memory.py              # Долгосрочная память проектов
│   └── ...
├── validators/                # 10 независимых валидаторов качества
├── trials/                    # Артефакты и эталонные прогоны 9 испытаний
├── candidate-joint-harness.py # Автономный исполнитель задач
├── candidate-project-driver.py# Драйвер управления проектом
├── requirements.txt           # Зависимости Python
├── LORE.md                    # Философия, предыстория и архитектура
├── INSTRUCTIONS.md            # Данное руководство
└── TASKS_COMPLETED.md         # Реестр всех 217 выполненных задач
```
