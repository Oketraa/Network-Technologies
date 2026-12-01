# RoboTaxi

Веб-приложение для пассажиров беспилотного такси. Пассажир входит по номеру телефона, выбирает маршрут, оформляет поездку и при необходимости пишет в поддержку. Приложение и почтовый ящик для кодов входа можно запустить вместе через Docker Compose.

## Что используется

Серверная часть написана на Python с FastAPI, запросы принимает Uvicorn. Данные хранятся в SQLite. Интерфейс сделан на HTML, CSS и JavaScript. Для карты используется Leaflet с OpenStreetMap, для поиска адресов — Nominatim, для расчёта маршрута — OSRM. Запросы к API можно выполнять в Swagger UI. Коды входа приходят в Mailpit.

## Структура

| Файл или папка | Назначение |
| --- | --- |
| `main.py` | Маршруты FastAPI и запуск сервера |
| `requirements.txt` | Зависимости Python |
| `robotaxi/` | Обработка запросов, логика приложения и работа с базой |
| `templates/` и `static/` | Страницы, стили, скрипты и изображения |
| `tests/` | Автотесты |
| `Dockerfile` | Сборка образа приложения |
| `compose.yaml` | Совместный запуск RoboTaxi и Mailpit |
| `run.ps1` | Локальный запуск в Windows |

## Запуск

Запустите Docker Desktop и выполните из корня репозитория:

```powershell
cd PZ12
docker compose up -d --build --wait
```

Откройте [приложение](http://127.0.0.1:8000). Коды входа доступны в [Mailpit](http://127.0.0.1:8025), операции API — в [Swagger UI](http://127.0.0.1:8000/docs). База SQLite хранится в томе `robotaxi-data`.

Для запуска в Windows без Docker нужен Python 3.11 или новее. В папке `PZ12` выполните в PowerShell:

```powershell
python -m pip install -r requirements.txt
.\run.ps1
```

## Автотесты

Тесты проверяют вход, заказ такси, обращение в поддержку и соответствие API описанию OpenAPI. Установите зависимости Python, как при запуске в Windows. Выполните в папке `PZ12`:

```powershell
python -m unittest discover -s tests -v
```
