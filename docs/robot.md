# Архитектура снежного робота

[← К обзору](../README.md)

## Как компоненты работали вместе

1. **RoboMaster EP Core** отдаёт через DJI SDK положение, углы, скорость и обороты колёс. ROS-драйвер применяет команды и контролирует свежесть данных.
2. **Raspberry Pi** исполняет маршрут, держит курс, управляет подвесом и собирает отчёт. Исполнитель принимает один запрос на запуск от браузера и дальше использует аппаратную телеметрию напрямую через ROS.
3. **Камера DJI** отдаёт H.264. Нода распознавания декодирует поток, находит объекты и передаёт независимые результаты детекторов и читателей. Пульт получает чистый JPEG, размеченный JPEG и структурированный статус.
4. **Ноутбук оператора** запускает отдельный снежный пульт Fleet. Он использует SSH-туннели для маршрута, видео и ROS-моста. Привязка SSH-ключа задаётся локально.

| Процесс | Исходники | Интерфейс |
| --- | --- | --- |
| Драйвер шасси, ручной ход, подвес | [`driver.py`](../setup/ros_robot/driver.py), [`teleop.py`](../setup/ros_robot/teleop.py), [`camera_view.py`](../setup/ros_robot/camera_view.py) | ROS, телеметрия DJI и сервисы `/camera/view/` |
| Маршрут и отчёт | [`snow_route.py`](../setup/ros_robot/snow_route.py), [`route_inspection.py`](../setup/ros_robot/route_inspection.py) | ROS, локальный API маршрута |
| Видео и распознавание | [`video.py`](../setup/ros_robot/video.py), [`vision_preview.py`](../setup/ros_robot/vision_preview.py), [`snow_preview.py`](../setup/ros_robot/snow_preview.py) | `/s1/camera/video`, `/s1/camera/preview`, `/vision/status`, `/vision/preview/compressed` |
| Веб-пульт | [`snow_desk.py`](../setup/fleet/snow_desk.py), [`pi_route.py`](../setup/fleet/competition/pi_route.py) | Локальный HTTP, SSH, Foxglove WebSocket |

## Как собрать окружение

- **На Raspberry Pi.** Нужны Linux ARM64, ROS 2 Lyrical, Cyclone DDS, `foxglove_bridge`, пакеты сообщений ROS и драйвер C1 при использовании лидара. Штатные службы запускаются под учётной записью `rtk`. Раскладка путей видна в юнитах: драйвер в `~/rtkbot/ros_robot`, маршрут в `~/rtkbot/private/snow-route`, Cyclone DDS в `~/rtkbot/web`. Мост использует [`navigation-bridge.yaml`](../setup/nav2/real/navigation-bridge.yaml). Подвес включается drop-in [`camera-gimbal.conf`](../setup/ros_robot/camera-gimbal.conf) для `rtk-s1-driver.service`. [Подключение исполнителя и проверка статуса](../setup/fleet/competition/PI-ROUTE.md).
- **DJI SDK.** Драйвер использует Python SDK DJI. Версии и SHA-256 исходных файлов заданы в [манифесте](../setup/dji-drive-wheels-source.json). Драйвер ищет каталог SDK `~/rtkbot/dji-wheel-sdk-20261029`. В тот же корень `~/rtkbot` помести манифест и [адаптер](../setup/s1-drive-wheels-stand.py). [DJI RoboMaster SDK](https://github.com/dji-sdk/RoboMaster-SDK)
- **Распознавание.** Для рабочего профиля нужны ONNX-модель `snow-480.onnx`, прототипы животных `animal-prototypes.npz` и среда с PyAV, OpenCV, NumPy и ONNX Runtime. [Drop-in распознавания](../setup/ros_robot/rtk-vision-preview-snow.conf) задаёт пути. Читатели и шаблон букв включены. Веса и исходные записи поставляются отдельно. [Скрипт обучения](vision/train_snow_detector.py)
- **На ноутбуке.** Скопируй [пример профиля](../setup/fleet/snow-pi.example.json) в `snow-pi.local.json`, укажи адрес и SSH-имя своей Pi и добавь проверенный ключ хоста в отдельный `known_hosts`. Укажи каталог совместимой сборки Lichtblick через `RTK_LICHTBLICK_DIR`. Ожидаемые имена файлов и SHA исходного модуля заданы в [`site.py`](../setup/fleet/competition/site.py). Пакет Lichtblick устанавливается отдельно. Из корня репозитория запусти `python setup/fleet/snow_desk.py --profile snow-pi.local.json` и открой [пульт](http://127.0.0.1:18091/).

## Происхождение исходников

Публичный срез собран из сохранённых исходников маршрута и пульта от 4 декабря, исходников подвеса для Raspberry Pi и отдельного исправления манометра того же дня. При экспорте совместили снежный профиль распознавания с чистым JPEG из полевого пульта, добавили нужные темы и сервисы в конфигурацию моста и вынесли параметры подключения в локальный профиль. Точная версия, запущенная на зачётных попытках, по журналу не установлена.
