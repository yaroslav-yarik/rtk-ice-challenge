const rtkDeskSamples = new WeakMap();
const rtkDeskBatteryExpiry = 5000;
const rtkDeskClockTolerance = 250;

function rtkDeskStamp(stamp) {
  const seconds = stamp?.sec;
  const nanos = stamp?.nanosec ?? stamp?.nsec;
  if(!Number.isSafeInteger(seconds) || seconds < 0 || !Number.isInteger(nanos)
    || nanos < 0 || nanos >= 1e9 || (!seconds && !nanos)) return undefined;
  return seconds * 1000 + nanos / 1e6;
}

function rtkDeskRobotFresh(stamp, robotNow, limit) {
  if(stamp === undefined || !Number.isFinite(robotNow)) return true;
  const age = robotNow - stamp;
  return age >= -rtkDeskClockTolerance && age <= limit;
}

function rtkTelemetryLabel(context) {
  const battery = rtkDeskSamples.get(context)?.latest.battery;
  if(!battery || battery.value === undefined || window.rtkBoardReady === false) return '';
  if(performance.now() - battery.arrival > rtkDeskBatteryExpiry
    || !rtkDeskRobotFresh(battery.stamp,context.rtkRobotNowMs?.(),rtkDeskBatteryExpiry)) return '';
  return 'Заряд '+battery.value+'%';
}

function rtkDeskTelemetry(context,currentFrame) {
  let cache = rtkDeskSamples.get(context);
  if(!cache) {
    cache = {latest:{},seen:new WeakSet()};
    rtkDeskSamples.set(context,cache);
  }
  const {latest:samples,seen} = cache;
  if(window.rtkBoardReady === false) {
    for(const sample of Object.values(samples)) sample.value = undefined;
  } else if(Array.isArray(currentFrame) && currentFrame.length) {
    const now = performance.now();
    const robotNow = context.rtkRobotNowMs?.();
    for(const event of currentFrame) {
      const message = event?.message;
      if(event?.topic !== '/s1/battery' || seen.has(event)) continue;
      const percentage = message?.percentage;
      if(message?.present === false || !Number.isFinite(percentage) || percentage < 0 || percentage > 1) continue;
      const value = Math.round(100 * percentage);
      seen.add(event);

      const stamp = rtkDeskStamp(message?.header?.stamp);
      const receiveStamp = rtkDeskStamp(event.receiveTime);
      const previous = samples.battery;
      if((stamp !== undefined && stamp === previous?.stamp)
        || (stamp === undefined && receiveStamp !== undefined && receiveStamp === previous?.receiveStamp)) continue;
      if(!rtkDeskRobotFresh(stamp,robotNow,rtkDeskBatteryExpiry)) continue;
      // A synchronized robot clock can establish a new epoch after a clock correction.
      if(stamp !== undefined && previous?.stamp > stamp
        && !(Number.isFinite(robotNow) && previous.stamp - robotNow > rtkDeskClockTolerance)) continue;

      samples.battery = {value,arrival:now,stamp,receiveStamp};
    }
  }

  const target = document.getElementById('desk-telemetry');
  const label = rtkTelemetryLabel(context);
  if(target && target.textContent !== label) target.textContent = label;
  return label;
}

const rtkCitySensors = [
  {topic:"/s1/esc/rpm", label:"Обороты колёс", count:4,
    format:values => values.map(Math.round).join(" / ") + " об/мин"},
  {topic:"/s1/sdk/imu_raw", label:"IMU DJI", count:6,
    format:values => "a [" + values.slice(0,3).map(value => value.toFixed(2)).join(" / ") +
      "] · ω [" + values.slice(3).map(value => value.toFixed(2)).join(" / ") + "]"},
];

function rtkCitySensorsPanel({context}) {
  const [values,setValues] = a.useState({});
  a.useLayoutEffect(() => {
    const samples = new Map(), seen = new WeakSet();
    const clear = () => { samples.clear(); setValues({}); };
    let timer;
    const refresh = () => {
      const now = performance.now();
      const current = Object.fromEntries([...samples]
        .filter(([,sample]) => now - sample.arrival < 800)
        .map(([topic,sample]) => [topic,sample.value]));
      setValues(previous => rtkCitySensors.every(({topic}) => previous[topic] === current[topic])
        ? previous : current);
    };
    const receive = (state,done) => {
      try {
        if (window.rtkBoardReady === false) return;
        const arrival = performance.now();
        for (const event of state.currentFrame ?? []) {
          if (!event || seen.has(event)) continue;
          seen.add(event);
          const sensor = rtkCitySensors.find(({topic}) => topic === event.topic);
          if (!sensor || event.message?.data?.length !== sensor.count) continue;
          const data = Array.from(event.message.data);
          if (data.every(Number.isFinite)) samples.set(sensor.topic,{value:sensor.format(data),arrival});
        }
      } finally { done(); }
    };
    const toggle = open => {
      if (open && timer === undefined) {
        context.onRender = receive;
        context.watch("currentFrame");
        context.subscribe(rtkCitySensors.map(({topic}) => ({topic})));
        timer = setInterval(refresh,250);
      } else if (!open && timer !== undefined) {
        clearInterval(timer);
        timer = undefined;
        context.onRender = undefined;
        context.unsubscribeAll();
        clear();
      }
    };
    context.rtkOnSensorsToggle = toggle;
    window.addEventListener("rtk-disconnect",clear);
    return () => {
      window.removeEventListener("rtk-disconnect",clear);
      if (context.rtkOnSensorsToggle === toggle) delete context.rtkOnSensorsToggle;
      if (timer !== undefined) {
        clearInterval(timer);
        context.onRender = undefined;
        context.unsubscribeAll();
      }
    };
  },[context]);
  return t.jsxs("div",{className:"competition-inspection",children:[
    t.jsx(rtkCitySignsReference,{}),
    t.jsxs("details",{onToggle:event=>context.rtkOnSensorsToggle?.(event.currentTarget.open),children:[
      t.jsx("summary",{children:"Датчики и телеметрия"}),
      t.jsx("ul",{
        className:"inspection-list",
        children:rtkCitySensors.map(({topic,label}) => t.jsxs("li",{className:"inspection-record",children:[
          t.jsx("strong",{children:label}),
          t.jsx("span",{className:"inspection-value",children:values[topic] ?? "Ждём данные"}),
        ]},topic)),
      }),
    ]}),
  ]});
}
