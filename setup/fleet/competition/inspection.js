const rtkInspectionTopic = "/inspection/state";
const rtkInspectionExpiry = 3500; // The source publishes a complete snapshot every second.

const rtkCitySigns = [
  "Движение прямо",
  "Движение налево",
  "Движение направо",
  "Поворот налево запрещён",
  "Поворот направо запрещён",
  "Место остановки",
  "Место стоянки (парковка)",
  "Опасный объект",
];

function rtkCitySignsReference() {
  return t.jsxs("section", {children:[
    t.jsx("strong", {children:"Справочник знаков"}),
    t.jsx("ul", {className:"city-signs-list", children:rtkCitySigns.map((name,index) =>
      t.jsxs("li", {children:[t.jsx("span", {children:"Б." + (index + 1)}), " " + name]}, name))}),
  ]});
}

const rtkValveStops = ["А2","А4","Г4","Г2"];
const rtkValveFields = [["plate","Табличка"],["marker","ArUco"],["gauge","Манометр"],["animal","Животное"]];

function rtkInspectionText(input) {
  if (typeof input !== "string" || input.length > 80 || /[\p{C}\u2028\u2029]/u.test(input)) return undefined;
  return input.trim() || undefined;
}

function rtkRouteValveRows(snapshot) {
  const valid = value => Number.isInteger(value?.index) && value.index >= 1 && value.index <= rtkValveStops.length
    && rtkValveStops[value.index - 1] === value.target;
  const report = new Map();
  if (Array.isArray(snapshot?.inspections)) {
    for (const result of snapshot.inspections) {
      if (valid(result)) report.set(result.index,result);
    }
  }
  const current = snapshot?.inspection;
  if (snapshot?.state === "inspecting" && valid(current) && !report.has(current.index)) report.set(current.index,current);
  return rtkValveStops.map((target, offset) => {
    const index = offset + 1;
    return {
      index,target, live:snapshot?.state === "inspecting" && valid(current) && current.index === index,
      fields:rtkValveFields.map(([key,label]) => ({label,text:rtkInspectionText(report.get(index)?.[key])})),
    };
  });
}

function rtkRouteInspections() {
  const [snapshot,setSnapshot] = a.useState(rtkPiRouteSnapshot);
  a.useLayoutEffect(() => {
    const update = event => {
      if (event.detail?.busy && !event.detail.run_id) return;
      setSnapshot(event.detail);
    };
    window.addEventListener("rtk-snow-result",update);
    setSnapshot(rtkPiRouteSnapshot);
    return () => window.removeEventListener("rtk-snow-result",update);
  }, []);
  return t.jsx("ol",{className:"inspection-list","aria-label":"Осмотры вентилей",
    children:rtkRouteValveRows(snapshot).map(({index,target,live,fields}) =>
      t.jsxs("li",{className:"inspection-record",children:[
        t.jsx("strong",{children:"Вентиль " + index + " · " + target}),
        live && t.jsx("p",{className:"inspection-value",children:"Идёт осмотр"}),
        ...fields.map(({label,text}) => t.jsx("p",{className:"inspection-value",children:label + ": " + (text ?? "—")},label)),
      ]},index)),
  });
}

function rtkInspectionRecords(raw) {
  if (typeof raw !== "string" || raw.length > 16384) return undefined;
  let records;
  try { records = JSON.parse(raw)?.records; }
  catch { return undefined; }
  if (!Array.isArray(records)) return undefined;

  const visible = new Map();
  for (const record of records) {
    const number = record?.number;
    if (!Number.isSafeInteger(number) || number < 1 || number > 4) continue;
    const gauge = rtkInspectionText(record.gauge), animal = rtkInspectionText(record.animal);
    if (gauge !== undefined || animal !== undefined) visible.set(number, {number, gauge, animal});
  }
  return [...visible.values()].sort((first, second) => first.number - second.number);
}

function rtkInspectionPanel({context,withReset=false,showField=false}) {
  const dataset = typeof document === "undefined" ? undefined : document.documentElement?.dataset;
  const routeInspection = !showField && withReset && dataset?.role === "snow" && dataset.board === "pi-1";
  const [records, setRecords] = a.useState([]);
  const fieldSamples = a.useRef({});
  a.useLayoutEffect(() => {
    setRecords(previous => previous.length ? [] : previous);
    const seen = new WeakSet();
    let signature = "[]";
    let expiry;
    const update = records => {
      const current = JSON.stringify(records);
      if (current === signature) return;
      signature = current;
      setRecords(records);
    };
    const clear = () => {
      clearTimeout(expiry);
      fieldSamples.current = {};
      update([]);
    };
    const render = (state, done) => {
      try {
        if (withReset && state.services && state.services !== context.rtkServices) {
          context.rtkServices = state.services;
          context.rtkOnServices?.(state.services);
        }
        if (window.rtkBoardReady === false) clear();
        if (!Array.isArray(state.currentFrame)) return;
        let latest;
        for (const event of state.currentFrame) {
          if (!event || seen.has(event)) continue;
          if (showField && rtkFieldTopics.includes(event.topic)) {
            seen.add(event);
            if (window.rtkBoardReady === false) continue;
            const sample = fieldSamples.current;
            rtkFieldMessage(sample, event.topic, event.message, performance.now());
            if (event.topic === rtkFieldScan && sample.scan && sample.scan.message === event.message) {
              window.dispatchEvent(new CustomEvent('rtk-snow-scan', {detail:event.message}));
            }
            continue;
          }
          if (event.topic !== rtkInspectionTopic) continue;
          seen.add(event);
          if (window.rtkBoardReady === false) continue;
          const records = rtkInspectionRecords(event.message?.data);
          if (records !== undefined) latest = records;
        }
        if (latest !== undefined) {
          clearTimeout(expiry);
          update(latest);
          if (latest.length) expiry = setTimeout(clear, rtkInspectionExpiry);
        }
      } finally {
        done();
      }
    };
    context.onRender = render;
    context.watch("currentFrame");
    if (withReset) context.watch("services");
    const url = showField && window.location && new URLSearchParams(window.location.search).get('ds.url');
    const closeFieldData = url ? rtkFieldLiveData(url, fieldSamples, {
      MessageReader:l(54423).MessageReader, parse:l(84876).parse,
    }) : undefined;
    const topics = showField ? (closeFieldData ? [] : rtkFieldTopics) : routeInspection ? [] : [rtkInspectionTopic];
    context.subscribe(topics.map(topic => ({topic})));
    window.addEventListener("rtk-disconnect", clear);
    return () => {
      clearTimeout(expiry);
      closeFieldData?.();
      window.removeEventListener("rtk-disconnect", clear);
      context.onRender = undefined;
      context.unsubscribeAll();
    };
  }, [context,withReset,showField,routeInspection]);

  if (showField) return t.jsx(rtkFieldMap,{samples:fieldSamples});
  return t.jsxs("div", {className:"competition-inspection", children:[
    withReset && t.jsx(rtkTaskControls,{context,role:"snow"}),
    routeInspection ? t.jsx(rtkRouteInspections,{}) : records.length ? t.jsx("ul", {className:"inspection-list", children:records.map(({number,gauge,animal}) =>
      t.jsxs("li", {className:"inspection-record", children:[
        t.jsx("strong", {children:"Арматура №" + number}),
        gauge !== undefined && t.jsx("span", {className:"inspection-value", children:"Манометр: " + gauge}),
        animal !== undefined && t.jsx("span", {className:"inspection-value", children:"Животное: " + animal}),
      ]}, number))})
    : t.jsx("p", {className:"inspection-empty", role:"status", children:"Показания пока не получены"}),
  ]});
}
