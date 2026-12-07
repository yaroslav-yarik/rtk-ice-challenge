const rtkTeleopTopic = "/teleop/cmd_vel";
const rtkDiscoveryMs = 220;
const rtkNeutralMs = 100;
const rtkPublisherIdleMs = 10_000;
const rtkNeutralTwist = {
  linear: {x: 0, y: 0, z: 0},
  angular: {x: 0, y: 0, z: 0},
};
const rtkDeskDrivers = new Set();
let rtkDeskActiveDriver;

const rtkPiRouteStates = new Set(["idle", "starting", "moving", "aiming", "inspecting", "waiting", "paused", "stopping", "completed", "stopped", "error"]);
const rtkPiRouteActive = state => ["starting", "moving", "aiming", "inspecting", "waiting", "paused", "stopping"].includes(state);
let rtkPiRouteSnapshot = {state:"idle",message:""};

async function rtkPiRouteRequest(action, data) {
  const options = {cache:"no-store",signal:AbortSignal.timeout(action === "status" ? 6500 : 3500)};
  if (data !== undefined) Object.assign(options, {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data),
  });
  if (action === "stop") options.keepalive = true;
  const reply = await fetch("pi-route/" + action, options);
  const result = await reply.json().catch(() => undefined);
  if ((!reply.ok && reply.status !== 409) || !rtkPiRouteStates.has(result?.state)
      || typeof result.message !== "string") {
    const error = new Error(result?.message || "Не удалось связаться с маршрутом на Pi");
    error.rejected = result?.delivered === false || (reply.status >= 400 && reply.status < 500);
    throw error;
  }
  return {ok:reply.ok,result};
}

function rtkDeskKeyboardBlocked(event) {
  const target = event.composedPath?.()[0] ?? event.target;
  return event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey
    || target?.closest?.('textarea,input,select,[contenteditable]:not([contenteditable="false"]),[role="textbox"],[role="combobox"],[role="slider"],[role="spinbutton"],dialog,[role="dialog"]')
    || document.querySelector('dialog[open],[role="dialog"][aria-modal="true"]:not([hidden]):not([aria-hidden="true"] *)');
}

function rtkDeskSetup(context) {
  const {control, controlRos} = document.documentElement?.dataset ?? {};
  const advertise = context.advertise?.bind(context);
  const unadvertise = context.unadvertise?.bind(context);
  const hasPublish = typeof context.publish === "function";
  let link;
  let descriptor;
  let attached = false;
  const connected = () => window.rtkBoardReady && context.rtkClockReady?.() &&
    (control ? link?.ready() : hasPublish && advertise && unadvertise);
  context.rtkInputReady = () => Boolean(connected());
  const detach = () => {
    if (!attached) return;
    attached = false;
    try {
      if (control) link?.unadvertise();
      else unadvertise(rtkTeleopTopic);
    } catch { /* Foxglove may already be disconnected. */ }
  };
  if (control) {
    context.rtkControlReady = () => Boolean(link?.ready());
    context.rtkOpenControl = () => {
      link ??= rtkControlLink(control, controlRos, () => {
        context.rtkClear?.(false);
        detach();
        context.rtkOnControlReady?.(false);
      }, {Client:l(38066).MJ, ...l(54423), parse:l(84876).parse}, () => context.rtkOnControlReady?.(true));
    };
    context.rtkCloseControl = () => {link?.close(); link = undefined;};
    context.rtkControlStop = () => link?.stop() ?? Promise.reject(new Error("Канал управления не готов"));
  }

  // Let rtkSetup supply the original TwistStamped schema, but retain it until an input.
  context.advertise = (topic, ...args) => {
    if (topic === rtkTeleopTopic) descriptor = args;
    else return advertise?.(topic, ...args);
  };
  context.unadvertise = (topic, ...args) => {
    if (topic !== rtkTeleopTopic) return unadvertise?.(topic, ...args);
    context.rtkClear?.();
    detach();
    descriptor = undefined;
  };
  context.rtkClaimPublisher = () => {
    if (!connected() || !descriptor) return false;
    if (attached) return true;
    attached = true;
    try {
      if (control) link.advertise(...descriptor);
      else advertise(rtkTeleopTopic, ...descriptor);
      return true;
    } catch {
      detach();
      return false;
    }
  };
  context.rtkReleasePublisher = detach;
  context.rtkCanDrive = () => attached && connected();
  context.rtkKeys = 0;
  if (control) {
    const publish = context.publish?.bind(context);
    context.publish = (topic, message) => topic === rtkTeleopTopic
      ? link.publish(message) : publish?.(topic, message);
  }
  const clock = rtkSetup(context);

  const publish = context.publish?.bind(context);
  context.publish = (topic, ...args) => {
    if (topic !== rtkTeleopTopic) return publish?.(topic, ...args);
    if (!attached) return;
    // Ignore any queued callback from a previous gesture during discovery or release.
    if (!context.rtkKeys && args[0] !== rtkNeutralTwist) return;
    if (!connected()) {
      context.rtkClear?.(false);
      detach();
      return;
    }
    try {
      return publish(rtkTeleopTopic, ...args);
    } catch (error) {
      // The WebSocket can drop before the hub's next status poll.
      context.rtkClear?.(false);
      detach();
      throw error;
    }
  };
  return clock;
}

function rtkKeyboard(root, action, context) {
  context.rtkOpenControl?.();
  const {role, board} = document.documentElement?.dataset ?? {};
  const keyboardOnly = ["city", "snow"].includes(role);
  const piRoute = role === "snow" && board === "pi-1";
  const keys = {KeyW: 0, KeyS: 1, KeyA: 2, KeyD: 3, ArrowLeft: 4, ArrowRight: 5};
  const held = new Set();
  let driving = false;
  let pending = null;
  let stream;
  let publisherSince;
  let publisherExpiry;
  let speedKey;
  const physicalKeys = new Set();
  let routeRequest;
  let stopRequested = false;
  let routeRevision = 0;
  let routeNotice;
  let startNotice;
  let pendingStart;
  let mounted = true;
  const routeBusy = () => piRoute && (routeRequest || rtkPiRouteActive(rtkPiRouteSnapshot.state));

  const releasePublisher = () => {
    clearTimeout(publisherExpiry);
    publisherSince = undefined;
    context.rtkReleasePublisher?.();
  };
  const claimPublisher = () => {
    if (piRoute && window.rtkSnowSimulation) return false;
    if (!context.rtkClaimPublisher?.()) return false;
    clearTimeout(publisherExpiry);
    publisherSince ??= performance.now();
    return true;
  };
  const keepPublisher = () => {
    publisherExpiry = setTimeout(releasePublisher, rtkPublisherIdleMs);
  };
  const sendHeld = () => {
    if (!driving || !context.rtkKeys || !context.rtkCanDrive?.()) return;
    try { context.publish(rtkTeleopTopic, rtkTwist(64 | context.rtkKeys)); }
    catch { clear(false); return; }
    if (driving && context.rtkKeys) stream = setTimeout(sendHeld, 40);
  };
  const emit = () => {
    let mask = 0;
    for (const key of held) mask |= 1 << keys[key];
    context.rtkKeys = mask;
    if (keyboardOnly) {
      clearTimeout(stream);
      sendHeld();
    } else {
      rtkEmit(context, action);
    }
  };
  const clear = (sendNeutral = true, keep = false) => {
    clearTimeout(pending);
    clearTimeout(stream);
    pending = null;
    speedKey = undefined;
    held.clear();
    if (driving) {
      driving = false;
      emit();
      if (sendNeutral && context.rtkCanDrive?.()) {
        try { context.publish(rtkTeleopTopic, rtkNeutralTwist); } catch { /* The robot watchdog handles link loss. */ }
      }
    }
    if (keep && keyboardOnly && publisherSince !== undefined && context.rtkCanDrive?.()) {
      keepPublisher();
    } else {
      releasePublisher();
    }
  };
  const waitForNeutral = () => {
    // Bridge advertisement precedes the first DDS sample. Neutral is the
    // ownership handoff, and nonzero requires the same gesture to remain held.
    const neutral = () => {
      if (!held.size || !context.rtkCanDrive?.()) return clear(false);
      try { context.publish(rtkTeleopTopic, rtkNeutralTwist); }
      catch { clear(false); return; }
      const start = () => {
        pending = null;
        if (!held.size || !context.rtkCanDrive?.()) return clear(false);
        driving = true;
        emit();
      };
      // The RDK stop gate needs a fresh zero before the next manual gesture.
      if (board === "rdk-x5" || !keyboardOnly) pending = setTimeout(start, rtkNeutralMs);
      else start();
    };
    const discovery = rtkDiscoveryMs - (performance.now() - publisherSince);
    if (discovery > 0) pending = setTimeout(neutral, discovery);
    else neutral();
  };
  const press = key => {
    if (rtkDeskActiveDriver !== context || !Object.hasOwn(keys, key) || held.has(key)) return;
    if (routeBusy()) {
      if (rtkPiRouteSnapshot.state !== "stopping" || routeRequest === "start") stopSnow(true);
      return;
    }
    if (!claimPublisher()) return;
    held.add(key);
    if (driving) emit();
    else if (pending === null) waitForNeutral();
  };
  const release = key => {
    if (!held.delete(key)) return;
    if (!held.size) clear(true, true);
    else if (driving) emit();
  };
  const down = event => {
    if (rtkDeskActiveDriver !== context || (piRoute && window.rtkSnowSimulation)) return;
    if (piRoute && Object.hasOwn(keys,event.code) && !event.repeat) physicalKeys.add(event.code);
    if (rtkDeskKeyboardBlocked(event)) return;
    if (context.rtkCameraKey?.(event)) {
      event.preventDefault();
      return;
    }
    const inPanel = keyboardOnly || root.contains(event.target);
    if (inPanel && (event.code === "ArrowUp" || event.code === "ArrowDown")) {
      event.preventDefault();
      if (!speedKey && !event.repeat) speedKey = event.code;
      if (speedKey === event.code) {
        rtkSetSpeed(context, context.rtkSpeed + (event.code === "ArrowUp" ? 0.1 : -0.1));
      }
      return;
    }
    if (event.repeat) return;
    if (Object.hasOwn(keys, event.code) && (event.code.startsWith("Key") || inPanel)) {
      event.preventDefault();
      press(event.code);
    }
  };
  const up = event => {
    physicalKeys.delete(event.code);
    if (speedKey === event.code) speedKey = undefined;
    release(event.code);
  };
  const saySnow = snapshot => {
    const {state,message,step,busy,run_id,inspection,inspections} = rtkPiRouteSnapshot;
    if (snapshot.state === state && snapshot.message === message && snapshot.step === step && snapshot.busy === busy
        && snapshot.run_id === run_id && JSON.stringify(snapshot.inspection) === JSON.stringify(inspection)
        && JSON.stringify(snapshot.inspections) === JSON.stringify(inspections)) return;
    rtkPiRouteSnapshot = snapshot;
    if (mounted) window.dispatchEvent(new CustomEvent("rtk-snow-result",{detail:snapshot}));
  };
  const setStartNotice = (message, state = rtkPiRouteSnapshot.state) => {
    startNotice = {state,message};
    saySnow({...rtkPiRouteSnapshot,busy:false,message});
  };
  const publishRouteStatus = result => {
    if (rtkPiRouteActive(result.state)) clear();
    if (startNotice?.state !== result.state) startNotice = undefined;
    let message = startNotice?.message ?? result.message;
    if (routeNotice && result.state === "stopped") message += " · Для ручного движения нажми клавишу заново";
    saySnow({...result,message});
  };
  const pollSnow = async () => {
    if (routeRequest || rtkDeskActiveDriver !== context) return;
    const revision = routeRevision;
    try {
      const {result} = await rtkPiRouteRequest("status");
      if (!mounted || revision !== routeRevision) return;
      if (pendingStart) {
        const {runId, onStart, error} = pendingStart;
        pendingStart = undefined;
        if (result.run_id && result.run_id !== runId && rtkPiRouteActive(result.state)) onStart?.();
        else if (!rtkPiRouteActive(result.state) && result.run_id === runId) {
          startNotice = {state:result.state,message:error};
        }
      }
      publishRouteStatus(result);
    } catch (error) {
      // A failed status request leaves the onboard route and its manual lock active.
      if (mounted && revision === routeRevision && !pendingStart && !startNotice) {
        const message = rtkPiRouteActive(rtkPiRouteSnapshot.state) ? "Жду статус маршрута от Pi…" : error.message;
        saySnow({...rtkPiRouteSnapshot,message});
      }
    }
  };
  const stopSnow = async (manual = false) => {
    if (!piRoute || rtkDeskActiveDriver !== context) return;
    if (manual) routeNotice = true;
    clear();
    if (routeRequest === "start") {
      stopRequested = true;
      return;
    }
    if (routeRequest === "stop") return;
    pendingStart = undefined;
    startNotice = undefined;
    routeRequest = "stop";
    routeRevision++;
    saySnow({...rtkPiRouteSnapshot,busy:true,message:"Останавливаю маршрут…"});
    try {
      const {result} = await rtkPiRouteRequest("stop", {});
      publishRouteStatus(result);
    } catch (error) {
      saySnow({...rtkPiRouteSnapshot,busy:false,message:error.message});
    } finally {
      routeRequest = undefined;
    }
  };
  const startSnow = async event => {
    if (!piRoute || window.rtkSnowSimulation) return;
    if (rtkDeskActiveDriver !== context) {
      if (!rtkDeskActiveDriver?.rtkStopPiRoute) setStartNotice("Выбери панель ручного управления и повтори запуск");
      return;
    }
    if (routeBusy()) return;
    if (document.hidden) {
      setStartNotice("Открой вкладку снежного пульта и повтори запуск");
      return;
    }
    if (held.size || physicalKeys.size || driving) {
      setStartNotice("Отпусти клавиши движения и нажми запуск ещё раз");
      return;
    }
    const {state:previousState,run_id:runId} = rtkPiRouteSnapshot;
    startNotice = undefined;
    clear();
    routeRequest = "start";
    routeRevision++;
    routeNotice = false;
    const {onStart, ...request} = event.detail ?? {};
    saySnow({state:"starting",busy:true,message:"Отправляю маршрут…"});
    try {
      const {ok,result} = await rtkPiRouteRequest("start", request);
      if (!ok) startNotice = {state:result.state,message:result.message};
      if (ok && rtkPiRouteActive(result.state)) onStart?.();
      publishRouteStatus(result);
    } catch (error) {
      if (error.rejected) {
        startNotice = {state:previousState,message:error.message};
        saySnow({state:previousState,run_id:runId,message:error.message});
      } else {
        pendingStart = {runId,onStart,error:error.message};
        saySnow({state:"starting",busy:true,message:"Ответ Pi задержался. Сверяю статус маршрута…"});
      }
    } finally {
      routeRequest = undefined;
      if (stopRequested) {
        stopRequested = false;
        void stopSnow();
      }
    }
  };
  const relinquishManual = () => { physicalKeys.clear(); clear(); };
  const hidden = () => { if (document.hidden) relinquishManual(); };
  const blur = event => { if (!root.contains(event.relatedTarget)) clear(); };
  const select = () => {
    if (rtkDeskActiveDriver === context) return;
    rtkDeskActiveDriver?.rtkClear?.();
    rtkDeskActiveDriver = context;
  };
  const focus = event => {
    select();
    if (!event.target?.closest?.("a,button,input,summary")) {
      root.focus({preventScroll:true});
      // DDS discovery can run while the operator selects the panel.
      if (keyboardOnly && !routeBusy() && !held.size && claimPublisher()) keepPublisher();
    }
  };
  const editingFocus = event => {
    if ((publisherSince !== undefined || speedKey) && rtkDeskKeyboardBlocked(event)) clear();
  };
  root.tabIndex = 0;
  root.setAttribute("aria-label", "Ручное управление шасси");
  Object.assign(context, {rtkPress: press, rtkRelease: release, rtkClear: clear});
  if (piRoute) {
    context.rtkStopPiRoute = () => void stopSnow();
    context.rtkPiRouteBusy = routeBusy;
  }
  rtkDeskDrivers.add(context);
  if (!rtkDeskActiveDriver) select();
  const events = [[root,"pointerdown",focus,true], [root,"focusin",select], [document,"keydown",down,true],
    [window,"keyup",up,true], [root,"focusout",blur], [document,"focusin",editingFocus],
    [window,"blur",relinquishManual], [document,"visibilitychange",hidden],
    [window,"rtk-snow-start",startSnow], [window,"rtk-snow-stop",() => void stopSnow()],
    [window,"rtk-snow-simulator",() => { if (piRoute) relinquishManual(); }],
    [window,"rtk-disconnect",() => clear(false)], [window,"pagehide",relinquishManual]];
  for (const [target,name,fn,capture] of events) target.addEventListener(name,fn,capture);
  const stopPolling = piRoute ? rtkPollVisible(pollSnow, 750) : undefined;
  return () => {
    mounted = false;
    stopPolling?.();
    for (const [target,name,fn,capture] of events) target.removeEventListener(name,fn,capture);
    clear();
    context.rtkCloseControl?.();
    rtkDeskDrivers.delete(context);
    if (rtkDeskActiveDriver === context) rtkDeskActiveDriver = rtkDeskDrivers.values().next().value;
    delete context.rtkPress;
    delete context.rtkRelease;
    delete context.rtkClear;
    delete context.rtkStopPiRoute;
    delete context.rtkPiRouteBusy;
  };
}

function rtkNavigationKeyboard(context) {
  const stop = event => {
    if (rtkDeskActiveDriver !== context || event.code !== "Space" || event.repeat
        || (window.rtkSnowSimulation && !context.rtkPiRouteBusy?.())
        || (!context.rtkPiRouteBusy?.() && rtkDeskKeyboardBlocked(event))) return;
    event.preventDefault();
    if (context.rtkStopPiRoute) context.rtkStopPiRoute();
    else {
      context.rtkClear?.();
      context.rtkTaskStop?.();
    }
  };
  document.addEventListener("keydown", stop, true);
  return () => document.removeEventListener("keydown", stop, true);
}

function rtkPollVisible(refresh, delay) {
  let stopped = false;
  let running = false;
  let timer;
  const poll = async () => {
    if (stopped || running || document.hidden) return;
    running = true;
    try { await refresh(); }
    finally {
      running = false;
      if (!stopped && !document.hidden) timer = setTimeout(poll, delay);
    }
  };
  const visibility = () => {
    clearTimeout(timer);
    void poll();
  };
  document.addEventListener("visibilitychange", visibility);
  void poll();
  return () => {
    stopped = true;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", visibility);
  };
}

function rtkCameraView({context}) {
  const compact = document.documentElement.dataset.role === "snow";
  const showKeys = compact || document.documentElement.dataset.role === "city";
  const [view, setView] = a.useState(null), [busy, setBusy] = a.useState(false);
  const [notice, setNotice] = a.useState("");
  const inFlight = a.useRef(false);
  const request = async name => {
    let timer;
    try {
      const reply = await Promise.race([
        context.callService("/camera/view/" + name, {}),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("Подвес не ответил")), 3000);
        }),
      ]);
      if (!reply?.success) throw new Error(reply?.message || "Подвес отклонил команду");
      return JSON.parse(reply.message);
    } finally { clearTimeout(timer); }
  };
  a.useEffect(() => {
    let active = true;
    const stop = rtkPollVisible(async () => {
      try {
        const status = context.rtkServices?.includes("/camera/view/status") ? await request("status") : null;
        if (active && !inFlight.current) setView(status);
      } catch {
        if (active && !inFlight.current) setView(null);
      }
    }, 200);
    return () => { active = false; stop(); };
  }, [context]);
  const cameraLocked = () => compact && (window.rtkSnowSimulation || context.rtkPiRouteBusy?.());
  const run = async name => {
    if (inFlight.current || cameraLocked()) return;
    inFlight.current = true;
    setBusy(true);
    setNotice("");
    try {
      await request(name);
      setView(previous => ({...previous, state:"moving", error:""}));
    }
    catch (error) { setNotice(error.message); }
    finally { inFlight.current = false; setBusy(false); }
  };
  const unavailable = name => cameraLocked() || !view?.ready || busy || view?.state === "moving" ||
    (["left","right","up","down","save"].includes(name) && !view.angle) ||
    (["left","right","recall"].includes(name) && view.mode !== "hold") ||
    (name === "recall" && !view.preset);
  const holding = view?.mode === "hold";
  const nextMode = holding ? "follow" : "hold";
  a.useEffect(() => {
    const directions = {KeyJ:"left", KeyL:"right", KeyI:"up", KeyK:"down"};
    const commands = {KeyU:"center", KeyO:"save", KeyP:"recall", KeyM:nextMode};
    const cameraKey = event => {
      if (!view?.ready) return false;
      const step = directions[event.code];
      const name = step || commands[event.code];
      if (!name) return false;
      if ((!event.repeat || step) && !unavailable(name)) void run(name);
      return true;
    };
    context.rtkCameraKey = cameraKey;
    return () => { if (context.rtkCameraKey === cameraKey) delete context.rtkCameraKey; };
  });
  const keyHint = key => t.jsx("kbd", {className:"camera-key-hint", "aria-hidden":true, children:key});
  const button = (name, label, key, title = label) => t.jsxs("button", {
    type:"button", disabled:unavailable(name), title:title + " (" + key + ")",
    "aria-label":title, "aria-keyshortcuts":key, onClick:()=>run(name), children:[label, showKeys && keyHint(key)],
  }, name);
  const noticeText = notice || (!view?.ready ? "Подвес недоступен" : view.error);
  return t.jsxs("div", {className:"camera-view", children:[
    t.jsxs("div", {className:"camera-directions", role:"group", "aria-label":"Направление камеры", children:[
      button("left", compact ? "←" : "Влево", "J", "Влево"),
      button("right", compact ? "→" : "Вправо", "L", "Вправо"),
      button("up", compact ? "↑" : "Вверх", "I", "Вверх"),
      button("down", compact ? "↓" : "Вниз", "K", "Вниз"),
    ]}),
    t.jsxs("div", {className:"actions", role:"group", "aria-label":"Ракурс камеры", children:[
      button("center", compact ? "Центр" : "В центр", "U", "В центр"),
      button("save", compact ? "Запомнить" : "Запомнить ракурс", "O", "Сохранить текущее положение камеры"),
      button("recall", compact ? "Вернуть" : "К ракурсу", "P", "Вернуться к запомненному положению камеры"),
    ]}),
    t.jsxs("div", {className:"camera-mode", children:[
      t.jsx("span", {className:view?.mode === "follow" ? "selected" : undefined, children:"Следовать"}),
      t.jsx("button", {type:"button", role:"switch", className:"camera-switch", "aria-label":"Удерживать направление камеры",
        "aria-checked":holding, "aria-keyshortcuts":"M", title:"Сменить режим подвеса (M)",
        disabled:unavailable(nextMode), onClick:()=>run(nextMode)}),
      t.jsx("span", {className:holding ? "selected" : undefined, children:"Удерживать"}),
      showKeys && keyHint("M"),
    ]}),
    noticeText && t.jsx("small",{role:"status",children:noticeText}),
  ]});
}

function rtkMappingPreview({context}) {
  const [grid, setGrid] = a.useState(null);
  const canvas = a.useRef(null);
  a.useEffect(() => {
    const receive = frame => {
      const event = frame?.findLast(item => item.topic === "/mapping/map");
      if (event) setGrid(event.message);
    };
    context.rtkOnMappingFrame = receive;
    return () => { if (context.rtkOnMappingFrame === receive) delete context.rtkOnMappingFrame; };
  }, [context]);
  a.useEffect(() => {
    if (!grid || !canvas.current) return;
    const {width, height} = grid.info ?? {};
    if (!Number.isInteger(width) || !Number.isInteger(height) || width < 1 || height < 1 ||
        grid.data?.length !== width * height) return;
    const scale = Math.min(1, 512 / Math.max(width, height));
    const cols = Math.max(1, Math.round(width * scale));
    const rows = Math.max(1, Math.round(height * scale));
    canvas.current.width = cols;
    canvas.current.height = rows;
    const ctx = canvas.current.getContext("2d");
    if (!ctx) return;
    const image = ctx.createImageData(cols, rows);
    for (let y = 0; y < rows; y++) {
      const sourceRow = (height - 1 - Math.floor(y * height / rows)) * width;
      for (let x = 0; x < cols; x++) {
        const occupancy = grid.data[sourceRow + Math.floor(x * width / cols)];
        const shade = occupancy < 0 || occupancy > 100 ? 105 : Math.round(242 - occupancy * 2.2);
        const offset = (y * cols + x) * 4;
        image.data[offset] = shade;
        image.data[offset + 1] = shade;
        image.data[offset + 2] = shade;
        image.data[offset + 3] = 255;
      }
    }
    ctx.putImageData(image, 0, 0);
  }, [grid]);
  return grid && t.jsx("canvas",{ref:canvas,role:"img","aria-label":"Карта занятости C1"});
}

function rtkMappingControls({context}) {
  const snow = document.documentElement.dataset.role === "snow";
  const [status, setStatus] = a.useState(null), [busy, setBusy] = a.useState(false);
  const [media, setMedia] = a.useState(null);
  const [note, setNote] = a.useState("");
  const action = a.useRef(null);
  const generation = a.useRef(0);
  const advertised = path => context.rtkServices?.includes(path);
  const call = async path => {
    let timer;
    try {
      const reply = await Promise.race([
        context.callService(path, {}),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("Робот не ответил")), 4000);
        }),
      ]);
      if (reply?.success === false) {
        const error = new Error(reply.message || "Робот отклонил команду");
        error.rejected = true;
        throw error;
      }
      if (reply?.success !== true) throw new Error("Команда не подтверждена");
      return JSON.parse(reply.message);
    } finally { clearTimeout(timer); }
  };
  a.useEffect(() => {
    setStatus(null);
    setMedia(null);
    setBusy(false);
    setNote("");
    let live = true;
    const stop = rtkPollVisible(async () => {
      const before = generation.current;
      const read = async (path, setValue) => {
        let value = null;
        try { if (advertised(path)) value = await call(path); } catch {}
        if (live && before === generation.current && !action.current) setValue(value);
      };
      await Promise.all([read("/mapping/status", setStatus), read("/camera/status", setMedia)]);
    }, 1200);
    return () => { live = false; stop(); action.current = null; };
  }, [context]);
  const recording = status?.state === "recording";
  const filming = media?.state === "recording";
  const mapStart = "/mapping/start", mapStop = "/mapping/finish", mapReset = "/mapping/reset";
  const videoStart = "/camera/record/start", videoStop = "/camera/record/stop", snapshot = "/camera/snapshot";
  const canStartMap = ["idle", "done", "error"].includes(status?.state) && status?.lidar_ready !== false && advertised(mapStart);
  const canFinishMap = recording && advertised(mapStop);
  const canReset = (recording || canStartMap) && status?.lidar_ready !== false && advertised(mapReset);
  const canStartVideo = ["idle", "error"].includes(media?.state) && advertised(videoStart);
  const canFinishVideo = filming && advertised(videoStop);
  const canSnapshot = !!media && !media.snapshot_busy && advertised(snapshot);
  const run = async (allowed, operation) => {
    if (action.current || !allowed) return;
    const ticket = {};
    generation.current++;
    action.current = ticket;
    setBusy(true);
    setNote("");
    const change = async path => {
      const fresh = await call(path);
      if (action.current === ticket) {
        (path.startsWith("/mapping/") ? setStatus : setMedia)(fresh);
      }
    };
    try {
      await operation(change);
    } catch (error) {
      if (action.current === ticket) setNote(error.message);
    } finally {
      if (action.current === ticket) {
        action.current = null;
        setBusy(false);
      }
    }
  };
  const startBoth = async change => {
    await change(videoStart);
    try { await change(mapStart); }
    catch (error) {
      if (!error.rejected) {
        throw new Error("Карта: " + error.message + " · Видео продолжает записываться.");
      }
      try { await change(videoStop); }
      catch (cameraError) {
        throw new Error("Карта: " + error.message + " · Камера: " + cameraError.message);
      }
      throw new Error("Карта: " + error.message + " · Начатый видеоклип сохраняется.");
    }
  };
  const stopBoth = async change => {
    const errors = [];
    for (const [label, path] of [["Камера", videoStop], ["Карта", mapStop]]) {
      try { await change(path); } catch (error) { errors.push(label + ": " + error.message); }
    }
    if (errors.length) throw new Error(errors.join(" · "));
  };
  const both = filming && recording;
  const combinedAvailable = both ? canFinishVideo && canFinishMap
    : canStartVideo && canStartMap && advertised(videoStop) && advertised(mapStop);
  const button = (label, allowed, path, title) => t.jsx("button", {
    type:"button", disabled:busy || !allowed, title, onClick:()=>void run(allowed, change=>change(path)),children:label,
  });
  const link = (path, label) => typeof path === "string" && /^\/capture-files\/[\w.-]+$/.test(path)
    ? t.jsx("a",{href: document.documentElement.dataset.media + path, target:"_blank", rel:"noreferrer", children:label}) : null;
  const seconds = Number.isFinite(status?.seconds) ? Math.max(0, Math.floor(status.seconds)) : 0;
  const states = {
    idle:"Готово к заезду",
    starting:"Запускается запись…",
    recording:"Запись C1 · " + Math.floor(seconds/60) + ":" + String(seconds%60).padStart(2, "0"),
    processing:"Строится карта…",
    done:status?.map_ready ? "Карта готова" : "Данные заезда сохранены",
    error:status?.error || "Ошибка построения карты",
  };
  const message = states[status?.state] || "Нет связи со службой карты";
  const cameraMessage = {
    idle:media?.last_video ? "Видео сохранено" : "Камера готова",
    recording:"Идёт запись видео",
    processing:"Сохраняется видео…",
    error:media?.error || "Ошибка записи видео",
  }[media?.state] || "Нет связи со службой записи видео";
  return t.jsxs("section",{className:"mapping-controls","aria-label":"Запись карты и видео",children:[
    t.jsxs("div",{className:"actions",children:[
      t.jsx("button",{type:"button",className:"record-both",disabled:busy || !combinedAvailable,
        onClick:()=>void run(combinedAvailable,both ? stopBoth : startBoth),
        children:both ? "Завершить карту и видео" : "Начать карту и видео"}),
      button(recording ? "Завершить карту" : "Начать карту", recording ? canFinishMap : canStartMap, recording ? mapStop : mapStart),
      button(filming ? "Завершить видео" : "Начать видео", filming ? canFinishVideo : canStartVideo, filming ? videoStop : videoStart),
      (snow || advertised(mapReset)) && button("Сбросить карту и старт", canReset, mapReset,
        "Текущая позиция и направление станут началом координат новой карты"),
      button("Снимок", canSnapshot, snapshot),
      link(media?.last_video,"Открыть MP4"),link(media?.last_snapshot,"Открыть снимок"),
    ]}),
    t.jsx("small",{role:"status",children:message}),
    t.jsx("small",{role:"status",children:cameraMessage}),
    note && t.jsx("small",{role:"status",children:note}),
    typeof status?.lidar_ready === "boolean" && t.jsx("small",{role:"status",
      children:status.lidar_ready ? "Лидар C1 в работе" : "Ждём скан лидара C1"}),
    t.jsx(rtkMappingPreview,{context},status?.run),
    ["done", "error"].includes(status?.state) && status.run && t.jsx("small",{children:"Заезд " + status.run}),
  ]});
}

function rtkControls({context}) {
  const {role} = document.documentElement.dataset;
  const [speed, setSpeed] = a.useState(context.rtkSpeed);
  const [controlReady, setControlReady] = a.useState(() => context.rtkControlReady?.());
  a.useEffect(() => {
    context.rtkOnSpeed = setSpeed;
    context.rtkOnControlReady = setControlReady;
    setControlReady(context.rtkControlReady?.());
    const timer = setInterval(() => { void context.rtkSyncClock?.(); }, 5000);
    const telemetry = setInterval(() => rtkDeskTelemetry(context), 1000);
    return () => {
      clearInterval(timer);
      clearInterval(telemetry);
      delete context.rtkOnSpeed;
      delete context.rtkOnControlReady;
    };
  }, [context]);
  return t.jsxs("div",{className:"competition-controls",children:[
    t.jsxs("label",{className:"speed",children:["Скорость",t.jsx("output",{children:speed.toFixed(2)+" м/с"}),
      t.jsx("input",{type:"range","aria-label":"Скорость шасси",min:0,max:3.5,step:0.05,value:speed,
        onChange:event=>rtkSetSpeed(context,Number(event.target.value))})]}),
    context.rtkControlReady && t.jsx("small",{role:"status",children:controlReady
      ? "Управление на связи" : "Нет связи с управлением"}),
    t.jsxs("div",{className:"drive-keys","aria-label":"Клавиши управления",children:[
      t.jsx("small",{children:"Шасси: W/S — вперёд/назад · A/D — влево/вправо · ←/→ — поворот · ↑/↓ — скорость · Пробел — стоп"}),
      t.jsx("small",{children:"Башня: J/L — поворот · I/K — наклон · U — центр · O — запомнить · P — вернуть · M — режим"}),
    ]}),
    t.jsx("div",{className:"media",children:t.jsx(rtkCameraView,{context})}),
    t.jsx(rtkMappingControls,{context}),
    t.jsx(rtkTaskControls,{context,role,hideMissionButtons:true}),
  ]});
}
