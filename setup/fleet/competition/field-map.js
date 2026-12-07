const rtkFieldScan = '/scan';
const rtkFieldPosition = '/s1/sdk/position_m';
const rtkFieldAttitude = '/s1/sdk/attitude_deg';
const rtkFieldEsc = '/s1/esc/rpm';
const rtkFieldTopics = [rtkFieldScan, rtkFieldPosition, rtkFieldAttitude, rtkFieldEsc];
const rtkFieldRows = ['А', 'Б', 'В', 'Г'];
const rtkFieldSize = 3.2;
const rtkFieldExpiry = 700;
function rtkFieldCell(index) {
  const column = 4 - index % 4;
  const row = 3 - Math.floor(index / 4);
  return {
    name: rtkFieldRows[row] + column,
    row,
    x: (4.5 - column) * .8,
    y: (row + .5) * .8,
    vent: (row === 0 || row === 3) && (column === 2 || column === 4),
    facing: column === 4 ? '→' : '←',
  };
}

function rtkFieldRotate(x, y, angle) {
  return [x * Math.cos(angle) - y * Math.sin(angle), x * Math.sin(angle) + y * Math.cos(angle)];
}

function rtkFieldPose(position, attitude, alignment) {
  if (!alignment || !position || !attitude) return;
  const [dx, dy] = rtkFieldRotate(position.x - alignment.position.x, position.y - alignment.position.y,
                                  alignment.heading - alignment.yaw);
  return {x: alignment.cell.x + dx, y: alignment.cell.y + dy, yaw: attitude.yaw + alignment.heading - alignment.yaw};
}

function rtkFieldMessage(sample, topic, message, received, packetTime) {
  const {x, y} = message?.vector ?? {};
  const time = message?.header?.stamp;
  const nanos = time?.nanosec ?? time?.nsec;
  const stamped = Number.isFinite(time?.sec) && Number.isFinite(nanos) ? time.sec * 1000 + nanos / 1e6 : undefined;
  if (topic === rtkFieldPosition && Number.isFinite(x) && Number.isFinite(y)) {
    // Both translations were reversed on the snow field view. Heading has its own convention.
    sample.position = {x, y: -y, received, stamped};
  } else if (topic === rtkFieldAttitude && Number.isFinite(x)) {
    sample.attitude = {yaw: -x * Math.PI / 180, received, stamped};
  } else if (topic === rtkFieldEsc && message?.data?.length === 4 && Array.from(message.data).every(Number.isFinite)) {
    const [a,b,c,d] = message.data;
    // Measured Pi encoder sign and the field odometry profile's 50 mm wheel radius.
    sample.esc = {speed:(a-b-c+d) * (2 * Math.PI * .05 / 240),
      peak:Math.max(Math.abs(a),Math.abs(b),Math.abs(c),Math.abs(d)), received, stamped:packetTime};
  } else if (topic === rtkFieldScan && message?.header?.frame_id === 'laser'
      && Number.isFinite(message.angle_min) && Number.isFinite(message.angle_increment)
      && Number.isFinite(message.range_min) && Number.isFinite(message.range_max) && message.ranges?.length) {
    sample.scan = {message, received, stamped};
  }
}

// Keep field data independent of the player's frame cursor.
function rtkFieldLiveData(url, samples, {MessageReader, parse}) {
  const schemas = {
    [rtkFieldPosition]:'geometry_msgs/msg/Vector3Stamped',
    [rtkFieldAttitude]:'geometry_msgs/msg/Vector3Stamped',
    [rtkFieldEsc]:'std_msgs/msg/Float64MultiArray',
    [rtkFieldScan]:'sensor_msgs/msg/LaserScan',
  };
  let socket, retry;
  let closed = false;
  const connect = () => {
    socket = new WebSocket(url, ['foxglove.websocket.v1', 'foxglove.sdk.v1']);
    socket.binaryType = 'arraybuffer';
    const subscriptions = new Map();
    const seen = new Set();
    socket.onmessage = ({data}) => {
      if (typeof data === 'string') {
        const message = JSON.parse(data);
        if (message.op !== 'advertise') return;
        const added = [];
        for (const channel of message.channels) {
          if (!rtkFieldTopics.includes(channel.topic) || seen.has(channel.id)
              || channel.encoding !== 'cdr' || channel.schemaName !== schemas[channel.topic]) continue;
          const subscription = {id: subscriptions.size + 1, channelId: channel.id};
          const reader = new MessageReader(parse(channel.schema, {ros2:true}));
          subscriptions.set(subscription.id, {topic:channel.topic, reader});
          seen.add(channel.id);
          added.push(subscription);
        }
        if (added.length) socket.send(JSON.stringify({op:'subscribe', subscriptions:added}));
      } else if (data.byteLength >= 13 && window.rtkBoardReady !== false) {
        const packet = new DataView(data);
        if (packet.getUint8(0) !== 1) return;
        const subscription = subscriptions.get(packet.getUint32(1, true));
        if (!subscription) return;
        const message = subscription.reader.readMessage(new Uint8Array(data, 13));
        rtkFieldMessage(samples.current, subscription.topic, message, performance.now(),
          Number(packet.getBigUint64(5, true)) / 1e6);
      }
    };
    socket.onclose = () => {
      delete samples.current.position;
      delete samples.current.attitude;
      delete samples.current.esc;
      delete samples.current.scan;
      if (!closed) retry = setTimeout(connect, 1000);
    };
  };
  connect();
  return () => {
    closed = true;
    clearTimeout(retry);
    socket.close();
  };
}

function rtkFieldPoint(scan, pose, index) {
  const range = scan.ranges[index];
  if (!Number.isFinite(range) || range < scan.range_min || range > scan.range_max) return;
  const angle = scan.angle_min + scan.angle_increment * index;
  // C1 is mounted 12 cm forward with the laser X axis facing backward.
  const [dx, dy] = rtkFieldRotate(.12 - range * Math.cos(angle), -range * Math.sin(angle), pose.yaw);
  return [pose.x + dx, pose.y + dy];
}

function rtkFieldTrace(trail, pose) {
  if (!pose) {
    trail.gap = true;
    return;
  }
  const last = trail.points.at(-1);
  if (last && !trail.gap && Math.hypot(pose.x - last.x, pose.y - last.y) < .025) return;
  trail.points.push({x:pose.x, y:pose.y, start:trail.gap});
  trail.gap = false;
  if (trail.points.length > 1500) trail.points.shift();
}

function rtkFieldDraw(canvas, pose, scan, trail = [], cameraAngle, sweepTrail = [], sweepStops = []) {
  const pen = canvas.getContext('2d');
  if (!pen) return;
  const size = rtkFieldSize;
  const scale = canvas.width / size;
  const x = value => value * scale;
  const y = value => (size - value) * scale;
  pen.clearRect(0, 0, canvas.width, canvas.height);
  if (scan && pose) {
    pen.fillStyle = '#9bfcff';
    const stride = Math.max(1, Math.ceil(scan.ranges.length / 900));
    for (let index = 0; index < scan.ranges.length; index += stride) {
      const point = rtkFieldPoint(scan, pose, index);
      if (point) pen.fillRect(x(point[0]) - 2, y(point[1]) - 2, 4, 4);
    }
  }
  for (const [points,color] of [[trail,'#ffcb70'],[sweepTrail,'#78e6ff']]) {
    if (points.length < 2) continue;
    pen.save();
    pen.beginPath();
    points.forEach((point,index) => {
      if (index === 0 || point.start) pen.moveTo(x(point.x),y(point.y));
      else pen.lineTo(x(point.x),y(point.y));
    });
    pen.lineCap = pen.lineJoin = 'round';
    pen.strokeStyle = '#101b26';
    pen.lineWidth = 6;
    pen.stroke();
    pen.strokeStyle = color;
    pen.lineWidth = 3;
    pen.stroke();
    pen.restore();
  }
  for (const stop of sweepStops) {
    const nearX = x(stop.x);
    const oldX = x(stop.previousX);
    const pointY = y(stop.y);
    pen.save();
    pen.beginPath();
    pen.moveTo(x(stop.corridorX),pointY);
    pen.lineTo(nearX,pointY);
    pen.strokeStyle = '#d4f7ff';
    pen.lineWidth = 2;
    pen.stroke();
    pen.fillStyle = '#15232d';
    pen.beginPath();
    pen.arc(oldX,pointY,3,0,Math.PI*2);
    pen.fill();
    pen.stroke();
    pen.fillStyle = '#78e6ff';
    pen.strokeStyle = '#101b26';
    pen.beginPath();
    pen.arc(nearX,pointY,5,0,Math.PI*2);
    pen.fill();
    pen.stroke();
    pen.font = 'bold 21px sans-serif';
    pen.textAlign = stop.direction > 0 ? 'left' : 'right';
    const labelX = nearX + stop.direction * 9;
    pen.lineWidth = 4;
    pen.strokeText(stop.label,labelX,pointY-11);
    pen.fillText(stop.label,labelX,pointY-11);
    pen.restore();
  }
  if (!pose) return;
  pen.save();
  pen.translate(x(pose.x), y(pose.y));
  if (cameraAngle !== undefined) {
    const [dx,dy] = rtkFieldRotate(.68 * scale,0,pose.yaw + cameraAngle * Math.PI / 180);
    pen.strokeStyle = '#9bfcff';
    pen.lineWidth = 3;
    pen.setLineDash([6,4]);
    pen.beginPath();
    pen.moveTo(0,0);
    pen.lineTo(dx,-dy);
    pen.stroke();
    pen.setLineDash([]);
  }
  pen.rotate(-pose.yaw);
  pen.fillStyle = '#9bfcbb';
  pen.strokeStyle = '#101b26';
  pen.lineWidth = 3;
  pen.beginPath();
  pen.moveTo(15, 0);
  pen.lineTo(-10, -9);
  pen.lineTo(-6, 0);
  pen.lineTo(-10, 9);
  pen.closePath();
  pen.fill();
  pen.stroke();
  pen.restore();
}

const rtkSnowStartCell = rtkFieldCell(15);
const rtkSnowStartHeading = Math.PI / 2;
const rtkSnowRouteSpeed = {min:.10, max:1.50, initial:.50};
const rtkSnowFastSpeed = 1.5;
const rtkSnowFastAcceleration = .9;
const rtkSnowDemo = 'вперёд 0,8\nналево 90\nвперёд 1,6\nналево 90\nвперёд 0,8\nналево 90\nвперёд 0,3\nосмотр А2';

const rtkSnowPresetApproach = [{drive:.8},{turn:90},{drive:1.6},{turn:90},{drive:.8}];
const rtkSnowSweepSpeed = .35;
const rtkSnowAlignSpeed = .12;
const rtkSnowPreviousApproach = 24;
const rtkSnowDefaultApproaches = {'А2':30,'А4':30,'Г2':30,'Г4':30};
const rtkSnowApproachesKey = 'rtk-snow-approaches-v2';
const rtkSnowApproachCells = Object.keys(rtkSnowDefaultApproaches);
const rtkSnowApproachMax = 40;

function rtkSnowReadApproaches(values) {
  const entries = rtkSnowApproachCells.map(cell => [cell,String(values?.[cell] ?? '')]);
  if (entries.some(([,value]) => !/^\d{1,2}$/.test(value) || Number(value) > rtkSnowApproachMax)) return null;
  return Object.fromEntries(entries.map(([cell,value]) => [cell,Number(value)]));
}
function rtkSnowSavedApproaches() {
  try {
    const saved = rtkSnowReadApproaches(JSON.parse(window.localStorage.getItem(rtkSnowApproachesKey)));
    if (saved) return saved;
    const legacy = rtkSnowReadApproaches(JSON.parse(window.localStorage.getItem('rtk-snow-approaches')));
    return legacy && Object.values(legacy).some(value => value !== rtkSnowPreviousApproach)
      ? legacy : rtkSnowDefaultApproaches;
  } catch { return rtkSnowDefaultApproaches; }
}
function rtkSnowSweepStops(approaches) {
  return [0,2,12,14].map(index => {
    const cell = rtkFieldCell(index);
    const corridorX = rtkFieldCell(1).x;
    const direction = Math.sign(cell.x - corridorX);
    return {x:corridorX + direction * approaches[cell.name] / 100, previousX:corridorX + direction * rtkSnowPreviousApproach / 100,
      y:cell.y, corridorX, direction, label:approaches[cell.name] + ' см'};
  });
}
function rtkSnowCleaningRoute(preset, approaches) {
  const cleanGFirst = preset === 'route3';
  const sweep = cell => {
    const depth = approaches[cell] / 100;
    const cleaningDepth = !cleanGFirst && depth ? Math.min(.40, depth + .07) : depth;
    return [
      ...(!cleanGFirst ? [{pause:1.6, clean:cell, scan:true, visual:true}] : []),
      ...(depth ? [{drive:depth, clean:cell, align:true}] : []),
      {pause:2, clean:cell, scan:true, visual:true},
      ...(cleaningDepth > depth ? [{drive:cleaningDepth - depth, clean:cell, align:true}] : []),
      ...[.25,-.50,.50,-.50,.25].map(strafe => ({strafe, clean:cell})),
      ...(cleaningDepth ? [{drive:-cleaningDepth, clean:cell}] : []),
    ];
  };
  if (!cleanGFirst) return [
    ...rtkSnowPresetApproach.slice(0,3),
    {pause:1.6, clean:'А4', scan:true, visual:true, fixedCamera:true},
    ...rtkSnowPresetApproach.slice(3),
    {turn:90},...sweep('А2'),{turn:180},...sweep('А4'),
    {turn:90},{drive:-2.4},
    {turn:90},...sweep('Г2'),{turn:-180},...sweep('Г4'),
    {turn:90},{drive:1.6},{turn:90},{drive:1.6},{turn:-90},{drive:.8},
  ];
  return [
    ...rtkSnowPresetApproach,{drive:-2.4},
    {turn:90},...sweep('Г2'),{turn:-180},...sweep('Г4'),
    {turn:90},{drive:2.4},
    {turn:90},...sweep('А2'),{turn:180},...sweep('А4'),
    {turn:-90},{drive:.8},{turn:-90},{drive:1.6},{turn:-90},{drive:.8},
  ];
}

const rtkSnowCameraRoute = [
  ...rtkSnowPresetApproach,
  {inspect:'А2', cameraAngle:90},{inspect:'А4', cameraAngle:-90},
  {drive:-2.4},
  {inspect:'Г2', cameraAngle:90},{inspect:'Г4', cameraAngle:-90},
  {turn:Math.atan2(1.6,2.4)*180/Math.PI},{drive:Math.hypot(1.6,2.4)},
];
const rtkSnowPresets = {
  route1:[
    ...rtkSnowPresetApproach,
    {turn:90},{drive:.30},{inspect:'А2'},{drive:-.30},
    {turn:180},{drive:.30},{inspect:'А4'},{drive:-.30},
    {turn:90},{drive:-2.4},{turn:-90},{drive:.25},{inspect:'Г4'},{drive:-.25},
    {turn:180},{drive:.25},{inspect:'Г2'},{drive:-.25},
    {turn:-90},{drive:1.6},{turn:90},{drive:1.6},{turn:-90},{drive:.8},
  ],
  route2:rtkSnowCameraRoute,
  route4:rtkSnowCameraRoute,

};

function rtkSnowInspectionPreview(commands) {
  return commands.flatMap(command => {
    const target = command.inspect ?? (command.scan ? command.clean : undefined);
    if (!target) return [command];
    if (command.fixedCamera) return [{pause:command.pause, preview:target}];
    const start = command.cameraAngle ?? 0;
    const direction = Math.sign(start);
    const angles = direction ? [start,start-15*direction,start-30*direction] : [0,-15,15];
    const views = angles.map(cameraAngle => ({pause:1.2, cameraAngle, preview:target}));
    if (command.visual) views.push({pause:.2,cameraAngle:0,restore:target});
    return command.inspect ? [...views,command] : views;
  });
}

function rtkSnowCommands(text) {
  const lines = text.trim().split(/[;\n]+/).map(line => line.trim()).filter(Boolean);
  if (!lines.length || lines.length > 64) throw new Error('Введи от 1 до 64 команд');
  return lines.map((line,index) => {
    const [action,arg,...extra] = line.toLowerCase().split(/\s+/);
    const error = message => new Error('Команда ' + (index + 1) + ' · ' + message);
    if (!arg || extra.length) throw error('укажи действие и одно значение');
    if (action === 'осмотр') {
      const target = arg.toUpperCase().replace(/^A/,'А').replace(/^G/,'Г');
      if (!['А2','А4','Г4','Г2'].includes(target)) throw error('осмотр А2, А4, Г4 или Г2');
      return {inspect:target};
    }
    const amount = Number(arg.replace(',','.'));
    if (['вперёд','вперед','назад'].includes(action)) {
      if (!(amount >= .05 && amount <= 2.4)) throw error('расстояние от 0,05 до 2,4 м');
      return {drive:action === 'назад' ? -amount : amount};
    }
    if (['налево','направо'].includes(action)) {
      if (!(amount >= 5 && amount <= 180)) throw error('угол от 5 до 180°');
      return {turn:action === 'направо' ? -amount : amount};
    }
    throw error('вперёд, назад, налево, направо или осмотр');
  });
}

function rtkFieldAdvanceSimulation(run, seconds, speed) {
  while (seconds > 1e-8 && run.index < run.commands.length) {
    const command = run.commands[run.index];
    if (command.inspect) { run.motionSpeed = 0; return; }
    const turning = command.turn !== undefined;
    const sweeping = command.strafe !== undefined;
    const amount = turning ? command.turn * Math.PI / 180 : command.strafe ?? command.drive ?? command.pause;
    const left = Math.abs(amount) - run.progress;
    const fast = run.fast && command.drive !== undefined;
    const rate = fast ? Math.min(speed,rtkSnowFastSpeed,Math.sqrt(.12**2 + 2*rtkSnowFastAcceleration*run.progress),
      Math.sqrt(2*rtkSnowFastAcceleration*left))
      : turning ? .95 : sweeping ? Math.min(speed,rtkSnowSweepSpeed)
      : command.align ? Math.min(speed,rtkSnowAlignSpeed) : command.pause ? 1 : speed;
    const delta = Math.min(left, (fast ? Math.min(.04,seconds) : seconds) * rate);
    run.motionSpeed = turning || command.pause ? 0 : rate;
    if (sweeping) {
      rtkFieldTrace(run.sweepTrail,run.pose);
      run.trail.gap = true;
    } else if (run.sweepTrail) run.sweepTrail.gap = true;
    if (turning) run.pose.yaw += Math.sign(amount) * delta;
    else if (!command.pause) {
      const angle = run.pose.yaw + (sweeping ? Math.PI/2 : 0);
      run.pose.x += Math.cos(angle) * Math.sign(amount) * delta;
      run.pose.y += Math.sin(angle) * Math.sign(amount) * delta;
      rtkFieldTrace(sweeping ? run.sweepTrail : run.trail,run.pose);
    }
    seconds -= delta ? delta / rate : 0;
    if (delta < left) {
      run.progress += delta;
    } else {
      run.index++;
      run.progress = 0;
      run.motionSpeed = 0;
    }
  }
}

function rtkSnowSimPose(text) {
  const [x,y,degrees,...extra] = text.trim().split(/\s+/).map(value=>Number(value.replace(',','.')));
  if (extra.length || ![x,y,degrees].every(Number.isFinite)) throw new Error('Введи начальную позу: X, Y, угол через пробел');
  return {x,y,yaw:(degrees % 360) * Math.PI / 180};
}

function rtkSnowSavedCommands() {
  try { return window.localStorage.getItem('rtk-snow-commands') || rtkSnowDemo; }
  catch { return rtkSnowDemo; }
}

function rtkFieldMap({samples}) {
  const alignment = a.useRef(null);
  const trail = a.useRef({points:[], gap:false});
  const canvas = a.useRef(null);
  const simulation = a.useRef(null);
  const [mode,setMode] = a.useState(false);
  const [script,setScript] = a.useState(rtkSnowSavedCommands());
  const [simPose,setSimPose] = a.useState('2,8 0,4 90');
  const [preset,setPreset] = a.useState('route5');
  const [straight,setStraight] = a.useState('gyro');
  const [turning,setTurning] = a.useState('field');
  const [approachDraft,setApproachDraft] = a.useState(rtkSnowSavedApproaches());
  const [simStatus,setSimStatus] = a.useState('');
  const [target,setTarget] = a.useState('');
  const [observation,setObservation] = a.useState('');
  const [observations,setObservations] = a.useState([]);
  const [issue,setIssue] = a.useState('');
  const [routeResult, setRouteResult] = a.useState(rtkPiRouteSnapshot);
  const [regularSpeed, setRegularSpeed] = a.useState(rtkSnowRouteSpeed.initial);
  const [fastSpeed, setFastSpeed] = a.useState(rtkSnowFastSpeed);
  const fast = preset === 'route4';
  const cleaning = preset === 'route3' || preset === 'route5';
  const approaches = rtkSnowReadApproaches(approachDraft);
  const travelSpeed = fast ? fastSpeed : regularSpeed;
  const setTravelSpeed = fast ? setFastSpeed : setRegularSpeed;

  a.useEffect(() => () => { if (mode) window.rtkSnowSimulation = false; }, [mode]);

  a.useEffect(() => {
    const clearAlignment = () => {
      alignment.current = null;
      trail.current.gap = true;
    };
    const report = event => setRouteResult(event.detail);
    window.addEventListener('rtk-disconnect', clearAlignment);
    window.addEventListener('rtk-snow-result', report);
    return () => {
      window.removeEventListener('rtk-disconnect', clearAlignment);
      window.removeEventListener('rtk-snow-result', report);
    };
  }, []);

  a.useEffect(() => {
    const stops = cleaning && approaches ? rtkSnowSweepStops(approaches) : [];
    const render = () => {
      if (!canvas.current) return;
      const now = performance.now();
      if (mode) {
        const run = simulation.current;
        if (run) {
          if (!run.stopped) rtkFieldAdvanceSimulation(run,Math.min(.2,(now-run.last)/1000),travelSpeed);
          run.last = now;
          const current = run.commands[run.index];
          setTarget(run.stopped ? '' : current?.inspect || '');
          const angle = ((Math.round(run.pose.yaw * 180 / Math.PI) % 360) + 360) % 360;
          const pose = 'X ' + run.pose.x.toFixed(2) + ' м · Y ' + run.pose.y.toFixed(2) + ' м · ' + angle + '°';
          const stage = current?.preview
            ? 'Автоматический осмотр ' + current.preview + (current.cameraAngle === undefined ? ' · левая часть кадра' : ' · камера ' + current.cameraAngle + '°')
            : current?.restore ? 'Камера по центру · следование'
            : current?.align ? 'Подъезд по табличке · ' + current.clean + ' · до заданной глубины'
            : current?.clean
              ? current.pause ? 'Пауза 1 с у ' + current.clean
              : current.strafe ? 'Уборка ' + current.clean + (current.strafe > 0 ? ' · влево' : ' · вправо')
                : current.drive > 0 ? 'Подъезд к ' + current.clean : 'Выезд из ' + current.clean
            : current ? 'Шаг ' + (run.index+1) + ' из ' + run.commands.length : 'Маршрут завершён';
          const liveSpeed = run.fast ? ' · ' + (run.stopped ? 0 : run.motionSpeed ?? 0).toFixed(2) + ' м/с' : '';
          setSimStatus((run.stopped ? 'Остановлено' : stage) + ' · ' + pose + liveSpeed);
          rtkFieldDraw(canvas.current,run.pose,undefined,run.trail.points,
            run.stopped ? undefined : current?.cameraAngle,run.sweepTrail.points,
            stops);
        } else rtkFieldDraw(canvas.current,{...rtkSnowStartCell,yaw:rtkSnowStartHeading},
          undefined,[],undefined,[],stops);
        return;
      }
      const {scan, position, attitude} = samples.current;
      const ready = position && attitude && now - Math.min(position.received, attitude.received) < rtkFieldExpiry;
      if (ready && !alignment.current) {
        alignment.current = {position, yaw:attitude.yaw, heading:rtkSnowStartHeading, cell:rtkSnowStartCell};
      }
      const pose = ready ? rtkFieldPose(position, attitude, alignment.current) : undefined;
      const scanAligned = pose && scan && now - scan.received < rtkFieldExpiry && [position, attitude].every(data =>
        Math.abs(data.stamped === undefined || scan.stamped === undefined
          ? data.received - scan.received
          : data.stamped - scan.stamped) < 180);
      const start = {...rtkSnowStartCell, yaw:rtkSnowStartHeading};
      rtkFieldTrace(trail.current, pose);
      rtkFieldDraw(canvas.current, alignment.current ? pose : start, scanAligned ? scan.message : undefined,
        trail.current.points);
    };
    render();
    const timer = setInterval(render, 100);
    return () => clearInterval(timer);
  }, [samples,mode,preset,travelSpeed,approachDraft]);

  const readCommands = () => {
    try { setIssue(''); return rtkSnowCommands(script); }
    catch (error) { setIssue(error.message); return null; }
  };
  const simulate = () => {
    const commands = cleaning && approaches ? rtkSnowCleaningRoute(preset,approaches)
      : preset === 'custom' ? readCommands() : rtkSnowPresets[preset];
    if (!commands) return;
    let pose;
    try { pose = rtkSnowSimPose(simPose); }
    catch (error) { setIssue(error.message); return; }
    setObservation('');
    setObservations([]);
    setTarget('');
    simulation.current = {commands:rtkSnowInspectionPreview(commands),pose,fast,trail:{points:[{...pose}],gap:false},
      sweepTrail:{points:[],gap:true},index:0,progress:0,last:performance.now()};
  };
  const recordObservation = reading => {
    const run = simulation.current;
    if (!run || run.stopped || run.commands[run.index]?.inspect !== target) return;
    if (reading) setObservations(previous => [...previous,target + ' · ' + reading]);
    run.index++;
    run.progress = 0;
    setTarget('');
    setObservation('');
  };
  const start = () => {
    const commands = preset === 'custom' ? readCommands() : null;
    if ((preset === 'custom' && !commands) || (cleaning && !approaches)) return;
    const {position, attitude} = samples.current;
    const newAlignment = position && attitude && performance.now() - Math.min(position.received,attitude.received) < rtkFieldExpiry
      ? {position,yaw:attitude.yaw,heading:rtkSnowStartHeading,cell:rtkSnowStartCell}
      : null;
    window.dispatchEvent(new CustomEvent('rtk-snow-start',{detail:{
      speed:travelSpeed,
      straight,
      ...(turning === 'field' ? {turning} : {}),
      ...(commands ? {commands} : {preset}),
      ...(cleaning ? {approaches} : {}),
      onStart:() => {
        alignment.current = newAlignment;
        trail.current = {points:[{x:rtkSnowStartCell.x,y:rtkSnowStartCell.y}], gap:!newAlignment};
      },
    }}));
  };
  const active = routeResult.busy || rtkPiRouteActive(routeResult.state);
  const currentSim = simulation.current;
  const simActive = mode && currentSim && !currentSim.stopped && currentSim.index < currentSim.commands.length;
  const cameraAngle = currentSim?.commands[currentSim.index]?.cameraAngle;

  return t.jsxs('section',{className:'competition-field','aria-label':'Карта снежного поля',children:[
    t.jsxs('div',{className:'competition-field-controls',children:[
      t.jsxs('div',{className:'competition-field-toolbar',children:[
        t.jsx('button',{type:'button','aria-pressed':mode,disabled:!mode && active,onClick:() => {
          if (simulation.current) simulation.current.stopped = true;
          setIssue('');
          window.rtkSnowSimulation = !mode;
          if (!mode) window.dispatchEvent(new Event('rtk-snow-simulator'));
          setMode(!mode);
        },children:mode?'К роботу':'Симулятор'}),
        t.jsx('button',{type:'button',disabled:(cleaning && !approaches) || (mode ? Boolean(simActive) : active),onClick:mode ? simulate : start,
          children:mode ? 'Выполнить в симуляторе' : 'Выполнить на роботе'}),
        t.jsx('button',{type:'button',onClick:() => {
          if (mode) {
            if (simulation.current) simulation.current.stopped = true;
            setTarget('');
          } else window.dispatchEvent(new Event('rtk-snow-stop'));
        },children:'Стоп'}),
        t.jsxs('label',{className:'competition-field-speed',children:[
          mode ? 'Скорость симуляции' : 'Скорость маршрута',
          t.jsx('input',{type:'range','aria-label':'Скорость маршрута',min:rtkSnowRouteSpeed.min,
            max:fast ? rtkSnowFastSpeed : rtkSnowRouteSpeed.max,step:.01,value:travelSpeed,onChange:event => setTravelSpeed(event.target.valueAsNumber)}),
          t.jsx('output',{children:travelSpeed.toFixed(2).replace('.',',') + ' м/с'}),
        ]}),
      ]}),
      t.jsxs('div',{className:'competition-field-toolbar',children:[
        t.jsx('select',{'aria-label':'Маршрут',value:preset,disabled:active || Boolean(simActive),
          onChange:event=>{
            simulation.current = null;
            setSimStatus('');
            setObservations([]);
            setPreset(event.target.value);
            setIssue('');
          },children:[
            t.jsx('option',{value:'route1',children:'Маршрут 1 · повороты шасси'}),
            t.jsx('option',{value:'route2',children:'Маршрут 2 · повороты башни'}),
            t.jsx('option',{value:'route3',children:'Маршрут 3 · уборка с наведением'}),
            t.jsx('option',{value:'route4',children:'Маршрут 4 · быстрый осмотр'}),
            t.jsx('option',{value:'route5',children:'Маршрут 5 · осмотр и уборка'}),
            t.jsx('option',{value:'custom',children:'Свои команды'}),
          ]}),
        t.jsx('select',{'aria-label':'Прямой ход',value:straight,disabled:active || Boolean(simActive),
          onChange:event=>setStraight(event.target.value),children:[
            t.jsx('option',{value:'gyro',children:'Курс по гироскопу'}),
            t.jsx('option',{value:'encoders',children:'Курс по энкодерам'}),
          ]}),
        !mode && t.jsx('select',{'aria-label':'Режим поворота',value:turning,disabled:active,
          onChange:event=>setTurning(event.target.value),children:[
            t.jsx('option',{value:'relative',children:'Поворот на заданный угол'}),
            t.jsx('option',{value:'field',children:'Поворот до курса поля'}),
          ]}),
      ]}),
      cleaning && t.jsxs('fieldset',{className:'competition-field-approaches',disabled:active || Boolean(simActive),children:[
        t.jsx('legend',{children:'Подъезд от центра, см'}),
        ...rtkSnowApproachCells.map(cell => t.jsxs('label',{children:[cell,
          t.jsx('input',{'aria-label':'Подъезд к ' + cell + ', см',type:'number',
            min:0,max:rtkSnowApproachMax,step:1,value:approachDraft[cell],onChange:event => {
              const next = {...approachDraft,[cell]:event.target.value};
              setApproachDraft(next);
              const valid = rtkSnowReadApproaches(next);
              if (valid) {
                try { window.localStorage.setItem(rtkSnowApproachesKey,JSON.stringify(valid)); } catch {}
              }
            }})]},cell)),
        !approaches && t.jsx('small',{role:'alert',children:'Укажи целое число от 0 до 40 для каждой точки.'}),
      ]}),
      (mode || preset === 'custom') && t.jsxs('div',{className:'competition-field-script',children:[
        mode && t.jsxs('label',{children:['Начало · X Y курс (°)',
          t.jsx('input',{'aria-label':'Начальная поза симулятора',type:'text',value:simPose,maxLength:80,
            onChange:event=>setSimPose(event.target.value)})]}),
        preset === 'custom' && t.jsx('textarea',{'aria-label':'Команды маршрута',rows:5,maxLength:4096,value:script,onChange:event => {
          setScript(event.target.value);
          try { window.localStorage.setItem('rtk-snow-commands',event.target.value); } catch { /* Optional draft storage. */ }
        }}),
      ]}),
      issue && t.jsx('p',{role:'alert',children:issue}),
      mode && simStatus && t.jsx('p',{className:'competition-field-caption',role:'status',children:simStatus}),
      mode && target && t.jsxs('div',{className:'competition-field-script',children:[
        t.jsx('label',{htmlFor:'rtk-sim-observation',children:'Что увидел у ' + target
          + (cameraAngle === undefined ? '' : cameraAngle > 0 ? ' · башня влево' : ' · башня вправо')}),
        t.jsx('small',{id:'rtk-sim-observation-hint',children:'Запиши то, что видно. Например: «манометр 4 бар, животное волк».'}),
        t.jsx('input',{id:'rtk-sim-observation','aria-describedby':'rtk-sim-observation-hint',
          type:'text',maxLength:200,value:observation,onChange:event=>setObservation(event.target.value)}),
        t.jsxs('div',{className:'competition-field-toolbar',children:[
          t.jsx('button',{type:'button',disabled:!observation.trim(),onClick:()=>recordObservation(observation.trim()),
            children:currentSim.index + 1 === currentSim.commands.length ? 'Записать и завершить' : 'Записать и дальше'}),
          t.jsx('button',{type:'button',onClick:()=>recordObservation(''),children:'Пропустить осмотр'}),
        ]}),
      ]}),
      mode && observations.length > 0 && t.jsx('ul',{children:observations.map((value,index)=>t.jsx('li',{children:value},index))}),
      !mode && routeResult.message && t.jsx('p',{className:'competition-field-caption',role:'status',
        children:Number.isInteger(routeResult.step) ? "Шаг " + routeResult.step + " · " + routeResult.message : routeResult.message}),
    ]}),
    t.jsxs('div',{className:'competition-field-board',children:[
      t.jsx('div',{className:'competition-field-grid',children:Array.from({length:16},(_,index) => {
        const cell = rtkFieldCell(index);
        return t.jsxs('div',{
          'aria-label':cell.name + (cell.vent ? ', вентиль' : ''),
          children:[cell.name,cell.vent && t.jsx('span',{className:'competition-field-valve',children:'⊕ '+cell.facing})],
        },cell.name);
      })}),
      t.jsx('canvas',{ref:canvas,width:480,height:480,'aria-hidden':true}),
    ]}),
  ]});
}
