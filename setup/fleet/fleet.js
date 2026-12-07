"use strict";

const byId = (id) => document.getElementById(id);
const dialog = byId("restart-dialog");
const assignmentDialog = byId("assignment-dialog");
const boardDialog = byId("board-dialog");
const selectionKey = "rtk-fleet-manual-board";
const state = {
    robots: [],
    components: {},
    restartGroups: {},
    token: "",
    archiveUrl: null,
    legacyDeskLinks: false,
    assignments: null,
    slots: [],
    boards: [],
    manualId: storedSelection(),
    automaticId: null,
    selectedId: null,
    connection: "waiting",
};

const serviceStates = {
    active: ["Работает", "active"],
    inactive: ["Остановлен", "inactive"],
    failed: ["Ошибка", "failed"],
    activating: ["Запускается", "working"],
    deactivating: ["Останавливается", "working"],
    reloading: ["Перезагружается", "working"],
    refreshing: ["Обновляется", "working"],
    maintenance: ["Обслуживание", "working"],
    "not-found": ["Не установлен", "inactive"],
    missing: ["Не установлен", "inactive"],
    unavailable: ["Нет данных", "inactive"],
};
const restartImpact = {
    dji: "Останови робота, заверши маршрут и запись. Управление шасси и изображение могут временно пропасть.",
    camera: "Заверши запись. Изображение и распознавание могут временно пропасть.",
    lidar: "Останови робота и заверши маршрут. Скан лидара временно пропадёт.",
    web: "Останови робота и заверши маршрут. Пульт переподключится после перезапуска.",
};

let fleetView = "";
let panelView = "";
let restartTarget = null;
let assignmentDraft = null;
let boardDraft = null;
let activeAction = null;
let pollTimer;
let pollController;

function storedSelection() {
    try {
        return window.sessionStorage.getItem(selectionKey);
    } catch {
        return null;
    }
}

function selectBoard(id) {
    state.manualId = id;
    state.automaticId = null;
    state.selectedId = id;
    try {
        if (id) window.sessionStorage.setItem(selectionKey, id);
        else window.sessionStorage.removeItem(selectionKey);
    } catch {
        // Session storage can be disabled in a private browser context.
    }
}

function resolveSelection() {
    const assigned = (id) => state.robots.some((robot) => robot.id === id);
    if (!state.robots.length) return;
    if (state.manualId && !assigned(state.manualId)) selectBoard(null);
    if (!state.manualId && !assigned(state.automaticId)) {
        state.automaticId = state.robots.find(isOnline)?.id ?? null;
    }
    state.selectedId = state.manualId ?? state.automaticId ?? state.robots[0].id;
}

function beginAction() {
    activeAction = new AbortController();
    render();
    return activeAction;
}

function finishAction(action) {
    if (activeAction !== action) return;
    activeAction = null;
    render();
}

function status(text, variant) {
    const node = document.createElement("span");
    node.className = "status";
    node.dataset.state = variant;
    node.textContent = text;
    return node;
}

function isOnline(robot) {
    return Boolean(robot && state.connection === "online" && robot.online);
}

function loopbackHttpUrl(value) {
    if (typeof value !== "string" || !value) return null;
    try {
        const target = new URL(value, window.location.href);
        const isLoopback = ["localhost", "127.0.0.1", "[::1]"].includes(target.hostname);
        return isLoopback && target.protocol === "http:" && !target.username && !target.password
            ? target.href : null;
    } catch {
        return null;
    }
}

function fieldDeskUrl(robot, role) {
    const url = loopbackHttpUrl(robot.desks?.[role]);
    if (!url || !state.legacyDeskLinks) return url;
    const desk = new URL(url);
    if (desk.port === "17900" && desk.pathname === "/competition/" + robot.id + "/" + role + "/") desk.port = "18083";
    return desk.href;
}

function renderFleet() {
    const connection = byId("connection");
    connection.dataset.state = state.connection;
    connection.textContent = {
        waiting: "Подключение к панели",
        online: "Панель на связи",
        offline: "Переподключение к панели",
    }[state.connection];

    const archive = byId("archive");
    archive.hidden = state.archiveUrl === null;
    if (state.archiveUrl) archive.href = state.archiveUrl;
    else archive.removeAttribute("href");

    const assignmentButton = byId("open-assignment");
    assignmentButton.hidden = !state.assignments;
    const connectionButton = byId("open-connection");
    connectionButton.hidden = !state.boards.some((board) => Array.isArray(board.hosts));
    assignmentButton.disabled = connectionButton.disabled = state.connection !== "online"
        || !state.token || Boolean(activeAction);

    const robots = byId("robots");
    const empty = byId("empty");
    robots.hidden = state.robots.length === 0;
    empty.hidden = !robots.hidden;
    empty.textContent = {
        waiting: "Проверяем связь с роботами…",
        online: "В панели нет настроенных роботов.",
        offline: "Панель недоступна. Пробуем подключиться снова.",
    }[state.connection];

    const onlineCount = state.robots.filter(isOnline).length;
    byId("fleet-count").textContent = robots.hidden ? "" : "На связи " + onlineCount + " из " + state.robots.length;
    const snapshot = JSON.stringify([
        state.selectedId,
        state.connection,
        state.robots.map(({id, label, location, board, online, web, configured, desks}) => [id, label, location, board, online, web, configured, desks]),
    ]);
    if (snapshot === fleetView) return;
    fleetView = snapshot;
    const focusedId = robots.contains(document.activeElement) ? document.activeElement.dataset.robot : null;
    let restoreFocus = null;
    const desks = [];
    for (const robot of state.robots) {
        if (Object.keys(robot.desks || {}).length !== 1) continue;
        for (const [role, title] of [["city", "Мегаполис"], ["snow", "Ледяной вызов"]]) {
            const url = fieldDeskUrl(robot, role);
            if (!url) continue;
            const link = document.createElement("a");
            link.href = url;
            const field = document.createElement("strong");
            field.textContent = title;
            const board = document.createElement("span");
            board.className = "location";
            board.textContent = [robot.label, robot.board].filter(Boolean).join(" · ");
            const open = document.createElement("span");
            open.className = "desk-open";
            open.textContent = "Открыть пульт →";
            link.append(board, field, open);
            desks.push(link);
        }
    }
    const fieldDesks = byId("field-desks");
    fieldDesks.replaceChildren(...desks);
    fieldDesks.hidden = desks.length === 0;
    const cards = state.robots.map((robot) => {
        const card = document.createElement("button");
        card.type = "button";
        card.className = "robot";
        card.dataset.robot = robot.id;
        card.setAttribute("aria-pressed", String(robot.id === state.selectedId));
        const name = document.createElement("span");
        name.className = "robot-name";
        name.textContent = robot.label;
        const location = document.createElement("span");
        location.className = "location";
        const role = robot.desks && Object.keys(robot.desks);
        const task = role?.length === 1 ? (role[0] === "city" ? "Мегаполис" : "Ледяной вызов") : "";
        location.textContent = [robot.location, task].filter(Boolean).join(" · ");
        const connected = isOnline(robot);
        let connectionStatus = status("Нет связи", "offline");
        if (robot.configured === false && !connected) {
            connectionStatus = status("Нужна настройка", "waiting");
        } else if (connected) {
            connectionStatus = robot.web ? status("На связи", "online") : status("Вебморда недоступна", "waiting");
        }
        card.append(name, location);
        if (robot.board) {
            const board = document.createElement("span");
            board.className = "robot-board";
            board.textContent = robot.board;
            card.append(board);
        }
        card.append(connectionStatus);
        card.addEventListener("click", () => {
            selectBoard(robot.id);
            render();
        });
        if (robot.id === focusedId) restoreFocus = card;
        return card;
    });
    robots.replaceChildren(...cards);
    restoreFocus?.focus();
}

function canRestart(robot, group) {
    return isOnline(robot) && Boolean(state.token) && !activeAction
        && Object.hasOwn(state.restartGroups, group) && Boolean(robot.restart_groups?.[group]?.units?.length);
}

function robotDetail(robot, connected) {
    if (state.connection !== "online") return "Проверка робота продолжится после подключения панели.";
    if (connected && robot.configured === false) return "Текущий SSH-туннель активен. Для следующего подключения добавь адрес платы.";
    if (connected) {
        return robot.detail && robot.detail !== "Подключено" ? robot.detail : "Плата на связи по SSH.";
    }
    if (robot.configured === false) return robot.detail || "В профиле робота нужен проверенный SSH-адрес.";
    const detail = robot.detail || "Связь с роботом потеряна.";
    return /переподключ/i.test(detail) ? detail : detail + " · Подключение повторяется автоматически.";
}

const djiUsbStates = {
    rndis: ["RNDIS · сетевой интерфейс", "active"],
    serial: ["Последовательный порт (VCP)", "working"],
    absent: ["DJI не обнаружен", "failed"],
};
const clockStates = {
    ready: ["Пройдена", "active"],
    waiting: ["Ожидается синхронизация", "working"],
    failed: ["Ошибка синхронизации", "failed"],
};
const driverStates = {
    ...serviceStates,
    active: ["Активна", "active"],
    inactive: ["Остановлена", "inactive"],
    "not-found": ["Не установлена", "inactive"],
};

function renderHardware(hardware, connected) {
    byId("hardware-panel").hidden = !hardware;
    if (!hardware) return;
    for (const [id, value, labels] of [
        ["dji-usb-status", hardware.dji_usb, djiUsbStates],
        ["clock-status", hardware.clock, clockStates],
        ["driver-status", hardware.driver, driverStates],
    ]) {
        const [text, variant] = connected && Object.hasOwn(labels, value)
            ? labels[value] : ["Нет данных", "inactive"];
        const time = id === "clock-status" && connected && Number.isSafeInteger(hardware.robot_time)
            ? " · " + new Date(hardware.robot_time * 1000).toLocaleString("ru-RU") : "";
        byId(id).replaceChildren(status(text + time, variant));
    }
}

function renderPanel() {
    const robot = state.robots.find((item) => item.id === state.selectedId);
    byId("robot-panel").hidden = !robot;
    if (!robot) {
        panelView = "";
        return;
    }

    const connected = isOnline(robot);
    const detail = robotDetail(robot, connected);
    const endpoint = connected && robot.endpoint ? "SSH · " + robot.endpoint : "";
    const manual = loopbackHttpUrl(robot.manual_url);
    const groups = Object.entries(state.restartGroups);
    const snapshot = JSON.stringify([
        robot.id, robot.label, robot.location, robot.board, detail, endpoint, connected, manual,
        Boolean(state.token), Boolean(activeAction), groups, robot.restart_groups, robot.hardware, robot.desks,
    ]);
    if (snapshot === panelView) return;
    panelView = snapshot;

    byId("robot-title").textContent = robot.label;
    byId("robot-location").textContent = robot.location;
    byId("robot-board").textContent = robot.board || "";
    byId("robot-detail").textContent = detail;
    byId("robot-endpoint").textContent = endpoint;
    renderHardware(robot.hardware, connected);
    for (const role of ["city", "snow"]) {
        const link = byId("desk-" + role);
        const url = fieldDeskUrl(robot, role);
        link.hidden = !url;
        if (url) link.href = url;
        else link.removeAttribute("href");
    }
    byId("manual").disabled = !connected || !manual || Boolean(activeAction);
    byId("poweroff").disabled = !connected || !state.token || Boolean(activeAction);
    byId("component-note").textContent = connected
        ? (groups.length ? "" : "Группы перезапуска пока недоступны.")
        : "Статусы появятся после подключения.";

    const services = byId("services");
    const focusedGroup = services.contains(document.activeElement) ? document.activeElement.dataset.group : null;
    let restoreFocus = null;
    const rows = groups.map(([group, {label, description}]) => {
        const row = document.createElement("li");
        row.className = "service";
        const info = document.createElement("div");
        const title = document.createElement("strong");
        title.textContent = label;
        const groupState = connected ? robot.restart_groups?.[group]?.state : undefined;
        const [stateText, variant] = Object.hasOwn(serviceStates, groupState)
            ? serviceStates[groupState] : ["Нет данных", "inactive"];
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "Перезапустить";
        button.className = "restart";
        button.dataset.group = group;
        button.disabled = !canRestart(robot, group);
        button.setAttribute("aria-label", "Перезапустить " + label + " · " + robot.label);
        button.addEventListener("click", () => {
            const current = state.robots.find((item) => item.id === robot.id);
            if (state.selectedId !== robot.id || !canRestart(current, group)) return;
            const robotLabel = [current.label, current.board].filter(Boolean).join(" · ");
            const units = current.restart_groups[group].units;
            restartTarget = {
                robotId: robot.id, robotLabel, group, label, units: [...units],
                token: state.token, assignmentKey: JSON.stringify(state.assignments),
            };
            byId("restart-target").textContent = robotLabel + " · " + label;
            byId("restart-components").textContent = units.map((unit) => state.components[unit] || unit).join(" · ");
            byId("restart-impact").textContent = restartImpact[group] || "";
            dialog.returnValue = "";
            dialog.showModal();
        });
        if (group === focusedGroup && !button.disabled) restoreFocus = button;
        info.append(title, status(stateText, variant));
        const note = document.createElement("p");
        note.className = "detail";
        note.textContent = description;
        row.append(info, button, note);
        return row;
    });
    services.replaceChildren(...rows);
    restoreFocus?.focus();
}

function render() {
    renderFleet();
    renderPanel();
    if (boardDraft) renderBoardEditor();
}

function displayResult(message, tone) {
    const target = byId("action-message");
    target.hidden = false;
    target.dataset.state = tone;
    target.textContent = message;
}

function openOperator(key) {
    const robot = state.robots.find((item) => item.id === state.selectedId);
    if (!isOnline(robot) || activeAction) return;
    const target = loopbackHttpUrl(robot[key]);
    if (!target) return;
    window.open(target, "_blank", "noopener,noreferrer");
}

async function post(path, body, token, timeout, action) {
    const response = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-RTK-Token": token},
        body: JSON.stringify(body),
        signal: AbortSignal.any([action.signal, AbortSignal.timeout(timeout)]),
    });
    const payload = await response.json();
    return {
        ok: response.ok && payload.ok === true,
        message: typeof payload.message === "string" ? payload.message : "",
    };
}

async function poweroffRobot() {
    if (byId("poweroff").disabled) return;
    const robot = state.robots.find((item) => item.id === state.selectedId);
    if (!robot) return;
    const title = [robot.label, robot.board].filter(Boolean).join(" · ");
    if (!window.confirm("Выключить плату «" + title +
        "»? Сначала останови робота и заверши маршрут и запись.")) return;
    const action = beginAction();
    displayResult(title + " · Отправляем команду выключения…", "waiting");
    try {
        const {ok, message} = await post("/api/robots/" + encodeURIComponent(robot.id) + "/poweroff",
            {}, state.token, 16000, action);
        displayResult(title + " · " + (message || "Ответ от пульта не получен."),
            ok ? "online" : "offline");
    } catch {
        displayResult(title + " · Результат неизвестен. Проверь, выключилась ли плата.", "offline");
    } finally {
        await poll();
        finishAction(action);
    }
}

async function restart({robotId, robotLabel, group, label, units, token, assignmentKey}) {
    const robot = state.robots.find((item) => item.id === robotId);
    const title = robotLabel + " · " + label + ". ";
    if (state.connection === "online" && (token !== state.token || assignmentKey !== JSON.stringify(state.assignments))) {
        displayResult(title + "Настройки панели изменились. Выбери группу заново.", "offline");
        return;
    }
    if (!canRestart(robot, group)) {
        displayResult(title + "Перезапуск группы сейчас недоступен.", "offline");
        return;
    }
    if (JSON.stringify(robot.restart_groups[group].units) !== JSON.stringify(units)) {
        displayResult(title + "Состав группы изменился. Открой подтверждение ещё раз.", "offline");
        return;
    }

    const action = beginAction();
    displayResult(title + "Отправляем команду перезапуска…", "waiting");
    try {
        const {ok, message} = await post("/api/robots/" + encodeURIComponent(robotId) + "/restart",
            {group, expected_units: units}, token, 82000, action);
        if (activeAction !== action) return;
        displayResult(title + (message || (ok ? "Перезапуск выполнен." : "Команда отклонена.")),
            ok ? "online" : "offline");
    } catch {
        if (activeAction === action) {
            displayResult(title + "Результат перезапуска неизвестен. Проверь состояние группы.", "offline");
        }
    } finally {
        finishAction(action);
    }
}

function assignmentValues() {
    return assignmentDraft.fields.map((field) => field.value);
}

function updateAssignmentControls() {
    const values = assignmentValues();
    const duplicate = new Set(values).size !== values.length;
    const same = JSON.stringify(values) === JSON.stringify(assignmentDraft.previous);
    byId("assignment-error").textContent = duplicate ? "Каждую плату можно назначить только одному роботу." : "";
    byId("confirm-assignment").disabled = duplicate || same || Boolean(activeAction);
}

function openAssignments() {
    if (byId("open-assignment").disabled || !state.assignments) return;
    const slots = byId("assignment-slots");
    const previous = [...state.assignments];
    const fields = state.slots.map((slot, index) => {
        const label = document.createElement("label");
        label.textContent = [slot.label, slot.location].filter(Boolean).join(" · ");
        const field = document.createElement("select");
        for (const board of state.boards) {
            const option = document.createElement("option");
            option.value = board.id;
            option.textContent = board.label + (board.configured ? "" : " · адрес не задан");
            field.append(option);
        }
        field.value = previous[index];
        field.addEventListener("change", updateAssignmentControls);
        label.append(field);
        return {label, field};
    });
    slots.replaceChildren(...fields.map(({label}) => label));
    assignmentDraft = {previous, fields: fields.map(({field}) => field), token: state.token};
    updateAssignmentControls();
    assignmentDialog.showModal();
}

async function saveAssignments() {
    const draft = assignmentDraft;
    if (!draft || activeAction || byId("confirm-assignment").disabled) return;
    if (state.connection !== "online" || state.token !== draft.token
        || JSON.stringify(state.assignments) !== JSON.stringify(draft.previous)) {
        byId("assignment-error").textContent = "Назначения или связь изменились. Открой окно назначения заново.";
        return;
    }
    const boards = assignmentValues();
    if (new Set(boards).size !== boards.length) return;

    const action = beginAction();
    byId("cancel-assignment").disabled = true;
    for (const field of draft.fields) field.disabled = true;
    updateAssignmentControls();
    try {
        const {ok, message} = await post("/api/assignments", {boards, previous: draft.previous}, draft.token, 25000, action);
        if (activeAction !== action) return;
        if (ok) {
            assignmentDialog.close();
            displayResult(message || "Назначения плат сохранены.", "online");
            await poll();
        } else {
            byId("assignment-error").textContent = message || "Сохранить назначения не удалось.";
        }
    } catch {
        if (activeAction === action) {
            byId("assignment-error").textContent = "Результат сохранения неизвестен. Проверь текущие назначения.";
            await poll();
        }
    } finally {
        if (activeAction === action) {
            byId("cancel-assignment").disabled = false;
            for (const field of draft.fields) field.disabled = false;
            byId("confirm-assignment").disabled = false;
            finishAction(action);
        }
    }
}

function connectionSettings(board) {
    return {hostname: board.hostname, user: board.user, hosts: [...board.hosts]};
}

function editedConnection() {
    return {
        hostname: byId("board-hostname").value.trim(),
        user: byId("board-user").value.trim(),
        hosts: byId("board-hosts").value.split(/\r?\n/).map((address) => address.trim()).filter(Boolean),
    };
}

function loadBoardEditor() {
    const board = state.boards.find(({id}) => id === byId("board-choice").value);
    if (!board || !Array.isArray(board.hosts)) return;
    boardDraft = {id: board.id, previous: connectionSettings(board), token: state.token};
    byId("board-hostname").value = board.hostname;
    byId("board-user").value = board.user;
    byId("board-hosts").value = board.hosts.join("\n");
    byId("board-error").textContent = "";
    renderBoardEditor();
}

function openBoardEditor() {
    if (byId("open-connection").disabled) return;
    const boards = state.boards.filter((board) => Array.isArray(board.hosts));
    if (!boards.length) return;
    const choice = byId("board-choice");
    const options = boards.map((board) => {
        const option = document.createElement("option");
        option.value = board.id;
        option.textContent = board.label + (state.assignments?.includes(board.id) ? "" : " · резерв");
        return option;
    });
    choice.replaceChildren(...options);
    choice.value = boards.some(({id}) => id === state.selectedId) ? state.selectedId : boards[0].id;
    loadBoardEditor();
    boardDialog.showModal();
}

function renderBoardEditor() {
    const board = state.boards.find(({id}) => id === boardDraft.id);
    const connected = state.connection === "online";
    const online = connected && Boolean(board?.online);
    const current = editedConnection();
    const changed = JSON.stringify(current) !== JSON.stringify(boardDraft.previous);
    const conflict = connected && (!board || !Array.isArray(board.hosts)
        || boardDraft.token !== state.token
        || JSON.stringify(connectionSettings(board)) !== JSON.stringify(boardDraft.previous));
    const identityChanged = current.hostname !== boardDraft.previous.hostname || current.user !== boardDraft.previous.user;
    const lockedIdentity = online && identityChanged;
    const invalidHosts = current.hosts.length > 12 || new Set(current.hosts).size !== current.hosts.length;
    const busy = Boolean(activeAction);
    const statusText = !connected ? "Ждём связи с панелью."
        : online ? "Плата на связи. Новые адреса применятся при следующем подключении. Имя машины и пользователь доступны для правки после отключения."
        : board?.hosts?.length ? "Плата вне сети." : "Адреса платы ещё не заданы.";
    byId("board-connection-state").textContent = statusText;
    byId("board-pin").textContent = [board?.host_key_alias && "Псевдоним ключа SSH · " + board.host_key_alias,
        typeof board?.pin_detail === "string" && board.pin_detail].filter(Boolean).join(" · ");
    for (const id of ["board-hostname", "board-user"]) {
        byId(id).disabled = online || !connected || busy;
    }
    byId("board-hosts").disabled = !connected || busy;
    byId("board-choice").disabled = !connected || busy;
    byId("cancel-board").disabled = busy;
    byId("save-board").textContent = busy ? "Сохраняем…" : "Сохранить";
    byId("save-board").disabled = !connected || busy || !changed || !current.hostname
        || !current.user || conflict || lockedIdentity || invalidHosts;
    if (conflict) {
        byId("board-error").textContent = "Настройки изменились. Выбери плату заново или открой окно снова.";
    } else if (lockedIdentity) {
        byId("board-error").textContent = "Плата подключилась. Открой настройки заново, чтобы изменить адреса.";
    } else if (invalidHosts) {
        byId("board-error").textContent = "Укажи до 12 адресов без повторов.";
    }
}

async function saveBoard() {
    const draft = boardDraft;
    if (!draft || activeAction) return;
    renderBoardEditor();
    if (byId("save-board").disabled) return;
    const board = state.boards.find(({id}) => id === draft.id);
    const body = {...editedConnection(), previous: draft.previous};
    const action = beginAction();
    byId("board-error").textContent = "";
    try {
        const {ok, message} = await post("/api/boards/" + encodeURIComponent(draft.id) + "/connection",
            body, draft.token, 25000, action);
        if (activeAction !== action) return;
        if (ok) {
            boardDraft = null;
            boardDialog.close();
            displayResult(board.label + " · " + (message || "Настройки связи сохранены."), "online");
        } else {
            byId("board-error").textContent = message || "Настройки связи не сохранены.";
        }
        await poll();
    } catch {
        if (activeAction === action) {
            byId("board-error").textContent = "Результат сохранения неизвестен. Проверь настройки платы.";
            await poll();
        }
    } finally {
        finishAction(action);
    }
}

async function poll() {
    window.clearTimeout(pollTimer);
    pollController?.abort();
    const controller = new AbortController();
    pollController = controller;
    try {
        const response = await fetch("/api/fleet", {
            cache: "no-store",
            signal: AbortSignal.any([controller.signal, AbortSignal.timeout(6500)]),
        });
        if (!response.ok) throw new Error("Fleet status unavailable");
        const payload = await response.json();
        if (!Array.isArray(payload.robots) || !payload.components || typeof payload.components !== "object") {
            throw new Error("Invalid fleet status");
        }
        if (controller !== pollController) return;
        if (Array.isArray(payload.assignments) && Array.isArray(payload.slots)
            && Array.isArray(payload.boards) && payload.assignments.length === payload.slots.length) {
            state.assignments = payload.assignments;
            state.slots = payload.slots;
        } else {
            state.assignments = null;
        }
        state.boards = Array.isArray(payload.boards) ? payload.boards : [];
        state.archiveUrl = loopbackHttpUrl(payload.archive_url);
        state.legacyDeskLinks = payload.desk_port === undefined && new URL(window.location.href).port === "17900";
        state.robots = payload.robots;
        state.components = payload.components;
        state.restartGroups = payload.restart_groups || {};
        state.token = typeof payload.token === "string" ? payload.token : "";
        state.connection = "online";
        resolveSelection();
    } catch {
        if (controller !== pollController) return;
        state.connection = "offline";
        state.token = "";
    }
    if (controller !== pollController) return;
    pollController = null;
    render();
    pollTimer = window.setTimeout(poll, 3000);
}

byId("open-connection").addEventListener("click", openBoardEditor);
byId("board-choice").addEventListener("change", loadBoardEditor);
for (const id of ["board-hostname", "board-user", "board-hosts"]) {
    byId(id).addEventListener("input", () => {
        if (!boardDraft) return;
        byId("board-error").textContent = "";
        renderBoardEditor();
    });
}
byId("cancel-board").addEventListener("click", () => boardDialog.close());
byId("save-board").addEventListener("click", () => void saveBoard());
boardDialog.addEventListener("cancel", (event) => {
    if (activeAction) event.preventDefault();
});
boardDialog.addEventListener("close", () => {
    boardDraft = null;
});
byId("open-assignment").addEventListener("click", openAssignments);
byId("cancel-assignment").addEventListener("click", () => assignmentDialog.close());
byId("confirm-assignment").addEventListener("click", () => void saveAssignments());
assignmentDialog.addEventListener("cancel", (event) => {
    if (activeAction) event.preventDefault();
});
assignmentDialog.addEventListener("close", () => {
    assignmentDraft = null;
});
byId("manual").addEventListener("click", () => openOperator("manual_url"));
byId("poweroff").addEventListener("click", () => void poweroffRobot());
byId("cancel-restart").addEventListener("click", () => dialog.close("cancel"));
byId("confirm-restart").addEventListener("click", () => dialog.close("restart"));
dialog.addEventListener("close", () => {
    const target = restartTarget;
    restartTarget = null;
    if (target && dialog.returnValue === "restart") void restart(target);
});
window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    const action = activeAction;
    activeAction = null;
    action?.abort();
    restartTarget = null;
    assignmentDraft = null;
    boardDraft = null;
    for (const modal of [dialog, assignmentDialog, boardDialog]) {
        if (modal.open) modal.close();
    }
    byId("action-message").hidden = true;
    byId("cancel-assignment").disabled = false;
    state.connection = "waiting";
    state.token = "";
    render();
    void poll();
});
void poll();
