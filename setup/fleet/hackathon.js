"use strict";

(() => {
    const byId = id => document.getElementById(`hackathon-${id}`);
    const section = document.getElementById("hackathon");
    const start = byId("start");
    const reset = byId("reset");
    const drive = byId("drive");
    const back = byId("back");
    const mode = byId("mode");
    const mirrored = byId("mirrored");
    const position = byId("position");
    const frame = byId("console");
    const images = [[byId("camera"), "camera"], [byId("map"), "map"]];
    let options = null;
    let ready = false;
    let busy = false;
    let inConsole = false;
    let timer;
    let stateRequest = false;
    let nextStateTime = 0;
    let frameNumber = 0;
    let updateGeneration = 0;
    let syncControls = false;

    function text(element, value) {
        if (element.textContent !== value) element.textContent = value;
    }

    async function request(route, payload) {
        const init = {cache: "no-store", signal: AbortSignal.timeout(7500)};
        if (payload !== undefined) {
            init.method = "POST";
            init.headers = {"Content-Type": "application/json"};
            init.body = JSON.stringify(payload);
        }
        const response = await fetch(`/api/hackathon/${route}`, init);
        const data = await response.json();
        if (!response.ok) throw new Error(data.message || "Тренажёр недоступен.");
        return data;
    }

    function updatePositions(value = "0") {
        const names = options?.[mode.value]?.[Number(mirrored.checked)] ?? [];
        position.replaceChildren(...names.map((name, index) => {
            const option = document.createElement("option");
            option.value = String(index);
            option.textContent = name;
            return option;
        }));
        position.value = names[Number(value)] ? value : "0";
        reset.disabled = !names.length || busy;
    }

    function updateProgress(state) {
        text(byId("progress"), state.progress ?? "");
        text(byId("message"), state.message ?? "");
    }

    function updateControls(state) {
        mode.value = state.mode;
        mirrored.checked = Boolean(state.mirrored);
        updatePositions(String(state.start_index ?? 0));
        syncControls = false;
    }

    function previewActive() {
        return ready && section.open && !document.hidden && !inConsole;
    }

    function poll() {
        window.clearTimeout(timer);
        if (!previewActive()) return;
        frameNumber++;
        for (const [image, name] of images) {
            if (image.complete) image.src = `/api/hackathon/${name}.jpg?v=${frameNumber}`;
        }
        if (!busy && !stateRequest && Date.now() >= nextStateTime) {
            stateRequest = true;
            nextStateTime = Date.now() + 850;
            const generation = updateGeneration;
            request("state").then(state => {
                if (!previewActive() || generation !== updateGeneration) return;
                if (syncControls) updateControls(state);
                updateProgress(state);
            }).catch(error => {
                if (!previewActive() || generation !== updateGeneration) return;
                ready = false;
                byId("session").hidden = true;
                start.hidden = false;
                text(byId("status"), error.message);
            }).finally(() => { stateRequest = false; });
        }
        timer = window.setTimeout(poll, 220);
    }

    function showConsole(wanted) {
        if (inConsole && !wanted) {
            nextStateTime = 0;
            syncControls = true;
        }
        updateGeneration++;
        inConsole = wanted;
        byId("preview").hidden = wanted;
        byId("setup").hidden = wanted;
        drive.hidden = wanted;
        back.hidden = !wanted;
        frame.hidden = !wanted;
        if (wanted) frame.src = "http://127.0.0.1:17935/lichtblick/";
        else frame.removeAttribute("src");
        poll();
    }

    async function connect() {
        start.disabled = true;
        text(byId("status"), "Подключаем тренажёр…");
        try {
            await request("start", {});
            const [settings, state] = await Promise.all([request("options"), request("state")]);
            options = settings;
            updateControls(state);
            updateProgress(state);
            nextStateTime = Date.now() + 850;
            ready = true;
            byId("session").hidden = false;
            start.hidden = true;
            text(byId("status"), "");
            poll();
        } catch (error) {
            text(byId("status"), error.message);
        } finally {
            start.disabled = false;
        }
    }

    async function resetRun() {
        busy = true;
        updateGeneration++;
        syncControls = false;
        reset.disabled = true;
        drive.disabled = true;
        text(byId("status"), "");
        try {
            updateProgress(await request("reset", {
                mode: mode.value, mirrored: mirrored.checked, start_index: Number(position.value),
            }));
            nextStateTime = Date.now() + 850;
        } catch (error) {
            text(byId("status"), error.message);
        } finally {
            busy = false;
            reset.disabled = false;
            drive.disabled = false;
        }
    }

    start.addEventListener("click", connect);
    reset.addEventListener("click", resetRun);
    drive.addEventListener("click", () => showConsole(true));
    back.addEventListener("click", () => showConsole(false));
    function changeOptions() {
        syncControls = false;
        updatePositions();
    }
    mode.addEventListener("change", changeOptions);
    mirrored.addEventListener("change", changeOptions);
    section.addEventListener("toggle", () => {
        if (!section.open && inConsole) showConsole(false);
        else poll();
    });
    document.addEventListener("visibilitychange", poll);
    const openFromHash = () => { if (window.location.hash === "#hackathon") section.open = true; };
    window.addEventListener("hashchange", openFromHash);
    byId("link").addEventListener("click", () => { section.open = true; });
    openFromHash();
})();
